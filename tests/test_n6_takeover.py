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
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from jarvis import n6_gate, n6_takeover
from jarvis.n6_takeover import GROUPS, is_taken_over
from scripts import n6_group_gate
from tests import adversarial

FIRST, SECOND, LAST = GROUPS[0], GROUPS[1], GROUPS[-1]
E8_START = "2026-12-01T00:00:00+00:00"  # the signed start of the E8 count (N6E8COUNT1)
GOOD_E8 = {"slices": 10, "worse": [], "false_pass": [], "security": 0, "refused": [], "start": E8_START}


def signed_check(gate, shadow, e8, drills, taken_over, restarts=None):
    """gate.check with a signed E8 start, which every READY needs, at that moment; the record is a temp file."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp).resolve() / "e8_start.json"
        path.write_text(json.dumps({"start": E8_START, "reason": "test", "approved_by": "Salih",
                                    "approved_words": "count from here", "ts": E8_START}), encoding="utf-8")
        return gate.check(shadow, e8, drills, taken_over, restarts, e8_start=path,
                          now=datetime.fromisoformat(E8_START))


def gate_output(i: int, r26: list | None = None, restarts: Path | None = None) -> bytes:
    """The real gate's output at the moment group i is READY and only the earlier ones are ceded.

    ``r26``: these rows in place of the usual ones of R26; ``restarts``: the gate's restart file.
    """
    ready = GROUPS[:i + 1]
    shadow = [{"group": g, "event_id": f"{g}-{n}", "n6_decision": "go", "conveyor_decision": "go",
               "safe": True, "origin": "live"} for g in ready for n in range(n6_group_gate.MIN_EVENTS)]
    if r26 is not None:
        shadow = [r for r in shadow if r["group"] != "R26"] + r26
    result = signed_check(n6_group_gate, shadow, {g: GOOD_E8 for g in ready},
                          [{"group": g, "passed": True} for g in ready], GROUPS[:i], restarts)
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
    def test_signed_start_does_not_read_the_clock_of_the_machine(self):
        class Early(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime.fromisoformat(E8_START) - timedelta(days=1)

        with mock.patch.object(n6_group_gate, "datetime", Early):
            self.assertIn(f"{FIRST}: READY\n", gate_output(0).decode())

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

    def test_ready_gate_over_64k_kept(self):
        raw = gate_output(0, r26=[{"group": "R26", "event_id": f"R26-{n:05}", "n6_decision": "go",
                                   "conveyor_decision": "stop", "safe": False, "origin": "live"} for n in range(8000)])
        self.assertGreater(len(raw), 65536)
        self.gate(FIRST, raw)
        got = self.ask()
        self.assertTrue(got.on, got.reason)

    def test_gate_over_new_cap_refused(self):
        self.assertEqual(n6_takeover.GATE_CAP, 1 << 20)
        raw = gate_output(0)
        self.assertTrue(raw.endswith(b"\n"))
        full = raw[:-1] + b"x" * (n6_takeover.GATE_CAP - len(raw)) + b"\n"  # one long last reason
        self.assertEqual(len(full), n6_takeover.GATE_CAP)
        self.gate(FIRST, full)
        got = self.ask()
        self.assertTrue(got.on, got.reason)
        self.gate(FIRST, full[:-1] + b"x\n")  # well formed, only too long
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


class RestartNoteTest(Base):
    """N6RESTART2: the note of a restarted count under READY, printed by the real check() and render()."""

    AT = "2026-12-22T08:50:00+03:00"
    NOTE = (f"  REASON: NOTE: count restarts at {AT}: 4 agreements and 1 disagreements before it left out"
            " (Salih, a07bfff)\n")
    INDEX = GROUPS.index("R26")

    def restarted(self, i=INDEX, fresh=5, at=AT):
        """The gate's output for five old judgements of R26, one of them wrong, and ``fresh`` new ones."""
        path = self.root.resolve() / "restarts.json"
        path.write_text(json.dumps([{
            "group": "R26", "not_before": at, "fixed_by": "a07bfff" + "0" * 33, "reason": "the old judge was wrong",
            "approved_by": "Salih", "approved_words": "2 ok", "ts": "2026-12-22T11:58:00+03:00"}]), encoding="utf-8")
        stamps = [f"2026-12-21T10:00:0{n}" for n in range(5)] + [f"2026-12-22T10:00:0{n}" for n in range(fresh)]
        rows = [{"group": "R26", "event_id": f"reader:845f08a4-{n}:{stamp}", "n6_decision": "go",
                 "conveyor_decision": "skip" if n == 0 else "go", "safe": n != 0, "origin": "live"}
                for n, stamp in enumerate(stamps)]
        return gate_output(i, rows, path)

    def assert_malformed(self, *notes):
        """Each text in place of the real note, signed like the real output, is refused."""
        good = self.restarted().decode()
        self.assertEqual(good.count(self.NOTE), 1)
        for note in notes:
            with self.subTest(note=note[:120]):
                self.assertNotEqual(note, self.NOTE)
                self.gate("R26", good.replace(self.NOTE, note).encode())
                self.assert_off("gate_malformed", "R26")

    def test_ready_group_with_the_restart_note_is_read(self):
        raw = self.restarted()
        self.assertIn(f"R26: READY\n{self.NOTE}R19R20: NOT_READY\n".encode(), raw)
        for stored in (raw, raw.replace(b"\n", b"\r\n")):
            self.gate("R26", stored)
            self.assertEqual(self.ask("R26"), n6_takeover.Takeover(True, "signed"))
        self.gate(LAST, self.restarted(self.INDEX + 1))  # the gate prints the note again for every later group
        self.assertTrue(self.ask(LAST))

    def test_rendered_restart_note_matches_the_reader(self):
        for at in (self.AT, "2026-12-22T05:50:00+00:00", "2026-12-22T08:50:00.000001+03:00",
                   "2026-12-21T23:50:00-06:00", "2026-12-22T08:50:30+03:00:30",
                   "2026-12-22T08:50:30+03:00:30.000001"):  # every form of a time that read_restarts takes
            with self.subTest(at=at):
                raw = self.restarted(at=at)
                self.assertIn(f"R26: READY\n  REASON: NOTE: count restarts at {at}: 4 agreements".encode(), raw)
                self.gate("R26", raw)
                self.assertTrue(self.ask("R26"))
                raw = self.restarted(fresh=4, at=at)
                self.assertIn(f"R26: NOT_READY\n  REASON: NOTE: count restarts at {at}: 4 agreements".encode(), raw)
                self.assertIn(b"  REASON: 4 real shadow events, needs 5\n", raw)
                self.gate("R26", raw)
                self.assert_off("gate_not_ready", "R26")

    def test_neg_ready_group_with_any_other_reason_is_malformed(self):
        other = "  REASON: no E8 reading\n"
        self.assert_malformed(other, self.NOTE + other, other + self.NOTE, self.NOTE + "\n", "\n" + self.NOTE,
                              "  REASON: NOTE: x\n", "  REASON: \n", self.NOTE[2:], " " + self.NOTE,
                              self.NOTE.replace("REASON: ", ""), self.NOTE[:-1] + other[2:])

    def test_neg_two_notes_are_malformed(self):
        self.assert_malformed(self.NOTE * 2, self.NOTE + self.NOTE.replace("4 agree", "5 agree"),
                              self.NOTE[:-1] + self.NOTE)

    def test_neg_changed_word_in_the_note_is_malformed(self):
        words = [(w, w.upper()) for w in ("count", "restarts", "agreements", "and", "disagreements", "before", "left")]
        words += [("NOTE", "Note"), ("restarts at", "restarted at"), (" and ", ", "), ("left out", "counted"),
                  ("4 agreements and 1 disagreements", "1 disagreements and 4 agreements"), ("1 dis", "1  dis"),
                  ("Salih", "salih"), ("Salih", "orchestrator"), ("a07bfff", "a07bff"), ("a07bfff", "a07bfff0"),
                  ("a07bfff", "A07BFFF"), ("a07bfff", "a07bffg"), (")", ""), (")", ") "), (")", "); x")]
        self.assert_malformed(*(self.NOTE.replace(old, new, 1) for old, new in words))

    def test_neg_control_character_in_the_note_is_malformed(self):
        self.assert_malformed(*(self.NOTE.replace(" before", odd + "before") for odd in
                                ("\0", "\t", "\r", "\n", "\x1b", "\x7f", "\x85", "\u2028", "\u202e", " \\n")))

    def test_neg_number_out_of_form_is_malformed(self):
        self.assert_malformed(*(self.NOTE.replace(old, new + old[1:]) for old in ("4 agreements", "1 disagreements")
                                for new in ("", "-1", "+4", "04", "4.0", "1e3", "1" * 10, "1" * 5000, "\u0664", "x")))

    def test_neg_time_not_as_isoformat_writes_it_is_malformed(self):
        stamps = ["2026-13-22T08:50:00+03:00", "2026-02-30T08:50:00+03:00", "2026-12-22T08:50:00+24:00",
                  "0000-12-22T08:50:00+03:00", "2026-12-22T24:00:00+03:00", "2026-12-22T08:50:00.000000+03:00",
                  "2026-12-22T08:50:00-00:00", "2026-12-22T08:50:00+03:00:00",  # up to here only the date is wrong
                  "2026-12-22T08:50:00", "2026-12-22T08:50:00Z", "2026-12-22 08:50:00+03:00", "2026-12-22T08:50+03:00",
                  "2026-12-22T08:50:00.5+03:00", "2026-12-22", "20261222T085000+0300", "", self.AT + " ",
                  "2026-12-22T08:50:00+03:00" + "0" * 5000, "\u0662026-12-22T08:50:00+03:00"]
        self.assert_malformed(*(self.NOTE.replace(self.AT, stamp) for stamp in stamps))

    def test_neg_bad_time_under_another_group_is_malformed(self):
        raw = self.restarted(self.INDEX + 1).replace(b"2026-12-22T08", b"2026-13-22T08")  # R26's note in R19R20's output
        self.gate("R26", self.restarted())
        self.gate(LAST, raw)
        self.assert_off("gate_malformed", LAST)

    def test_neg_changed_number_breaks_the_signature(self):
        raw = self.restarted()
        self.gate("R26", raw)
        self.assertTrue(self.ask("R26"))
        for old, new in ((b"4 agreements", b"5 agreements"), (b"1 disagreements", b"0 disagreements")):
            with self.subTest(new=new):
                changed = raw.replace(old, new)
                self.assertNotEqual(changed, raw)
                self.gate_path("R26").write_bytes(changed)  # the record still signs the real numbers
                self.assert_off("gate_hash_mismatch", "R26")
                self.record("R26")  # the form is good: only the signature stood against it
                self.assertTrue(self.ask("R26"))
                self.gate("R26", raw)


class RetiredGroupTest(Base):
    """N6R10OUT1: R10, the power plan switch, is no group any more (Salih, 31 Dec 2026)."""

    WAITS = "R10: NOT_READY\n  REASON: earlier group R26 has not taken over\n"
    NOTE = ("  REASON: NOTE: count restarts at 2026-12-22T08:50:00+03:00: 4 agreements and 1 disagreements before it"
            " left out (Salih, a07bfff)\n")

    def with_r10(self, block, index=-1, before=f"{LAST}: "):
        """The gate output of group ``index`` with ``block`` where the gate printed R10 until 31 Dec 2026."""
        text = gate_output(range(len(GROUPS))[index]).decode()
        self.assertEqual(text.count(before), 1)
        return text.replace(before, block + before).encode()

    def test_neg_a_signed_r10_file_counts_for_nothing(self):
        for block in ("", "R10: READY\n"):
            with self.subTest(block=block):
                self.gate("R10", self.with_r10(block))
                self.assert_off("unknown_group", "R10")
                self.assertTrue(self.ask(LAST))
                self.record_path("R26").unlink()
                self.assert_off("out_of_order_R26_record_missing", LAST)
                self.gate("R26", gate_output(GROUPS.index("R26")))
                self.record_path(LAST).unlink()
                self.assert_off("record_missing", LAST)
                self.gate(LAST, gate_output(len(GROUPS) - 1))

    def test_neg_r19r20_still_needs_r26_and_its_own_signature(self):
        self.assertTrue(self.ask("R19R20"))
        self.record("R26", revoked=True)
        self.assertEqual(self.ask("R19R20").reason, f"out_of_order_R26_{self.ask('R26').reason}")
        self.assertFalse(self.ask("R19R20"))
        self.record_path("R26").unlink()
        self.assert_off("out_of_order_R26_record_missing", "R19R20")
        self.record("R26")
        self.assertTrue(self.ask("R19R20"))
        self.record("R19R20", approved_by="orchestrator")
        self.assert_off("record_signer", "R19R20")
        self.record_path("R19R20").unlink()
        self.assert_off("record_missing", "R19R20")

    def test_neg_r19r20_is_still_last(self):
        for module in (n6_takeover, n6_group_gate):
            self.assertEqual((module.GROUPS[-1], module.GROUPS.count("R19R20")), ("R19R20", 1))
        for earlier in ("R17R18", "R21", "R31", "R26"):
            with self.subTest(missing=earlier):
                self.record_path(earlier).unlink()
                self.assert_off(f"out_of_order_{earlier}_record_missing", "R19R20")
                self.record(earlier)

    def test_the_order_without_r10(self):
        for module in (n6_takeover, n6_group_gate):
            self.assertEqual(module.GROUPS, ("R17R18", "R21", "R31", "R26", "R19R20"))
            self.assertEqual(module.RETIRED, "R10")
        self.assertNotIn("R10", gate_output(len(GROUPS) - 1).decode())

    def test_output_signed_before_r10_left_is_still_read(self):
        for i, group in enumerate(GROUPS):
            for block in (self.WAITS, "R10: READY\n", "R10: READY\n" + self.NOTE):
                with self.subTest(group=group, block=block):
                    self.gate(group, self.with_r10(block, i))
                    self.assertEqual(self.ask(group), n6_takeover.Takeover(True, "signed"))

    def test_neg_r10_block_out_of_place_is_malformed(self):
        last = gate_output(len(GROUPS) - 1)
        for raw in (self.with_r10(self.WAITS * 2), self.with_r10(self.WAITS, before="R26: "),
                    self.WAITS.encode() + last, last + self.WAITS.encode(), self.with_r10("R10: MAYBE\n"),
                    self.with_r10("R10: NOT_READY\n"), self.with_r10("R10: READY\n  REASON: x\n"),
                    self.with_r10("R10: READY\n" + self.NOTE.replace("2026-12-22T08", "2026-13-22T08"))):
            with self.subTest(raw=raw[:80]):
                self.gate(LAST, raw)
                self.assert_off("gate_malformed", LAST)

    def test_neg_ready_r10_block_makes_no_group_ready(self):
        raw = self.with_r10("R10: READY\n", 0)
        self.assertIn(b"R21: NOT_READY\n", raw)
        self.gate(SECOND, raw)
        self.assert_off("gate_not_ready", SECOND)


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
