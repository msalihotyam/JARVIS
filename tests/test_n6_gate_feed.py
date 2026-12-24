"""N6GATEFEED1: the gate input built from the real sources (scripts/n6_gate_feed.py).

Every negative starts from the full fixture, which is READY once a signed E8 start and an E8 reading are given, and breaks one thing.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import io
import json
import os
import shutil
import sys
import tempfile
import tracemalloc
import unittest
from collections import UserString
from contextlib import chdir, contextmanager, redirect_stdout
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from unittest import mock

from tests.test_n6_takeover import GOOD_E8, gate_output, signed_check

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("n6_gate_feed", ROOT / "scripts" / "n6_gate_feed.py")
assert _SPEC is not None and _SPEC.loader is not None
feed = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_gate_feed"] = feed
_SPEC.loader.exec_module(feed)
gate = feed.gate
OUTPUTS = {g: gate_output(i) for i, g in enumerate(gate.GROUPS)}  # what the real gate prints when that group is READY

GROUP = "R31"  # third in the order: two takeover records are needed
SHA = "a" * 64  # of no stored gate output


class Named(str, Enum):
    """Equals a group id, but an f-string prints the member's name (Named.THIRD)."""

    THIRD = GROUP
    STRAY = "R99"


class Liar:
    """isinstance() asks __class__, and that may raise."""

    @property
    def __class__(self):
        raise RuntimeError("no class")


class NoName(type):
    """A metaclass whose classes raise when asked for their name."""

    @property
    def __name__(cls):
        raise RuntimeError("no name")


class Nameless(metaclass=NoName):
    pass


class NamelessError(Exception, metaclass=NoName):
    pass


class Trap(dict):
    """Raises a nameless error on every read."""

    def __getitem__(self, key):
        raise NamelessError

    def items(self):
        raise NamelessError


class Broken(str):
    """A group id in a str whose own ==, str() and format raise."""

    __eq__ = __str__ = __format__ = None
    __hash__ = str.__hash__


def row(i, **extra):
    return {"group": GROUP, "event_id": f"e{i}", "n6_decision": "fix", "conveyor_decision": "fix",
            "safe": False, "origin": "live", "port": "intseq", **extra}


def drill(**extra):
    return {"group": GROUP, "passed": True, "kind": "rehearsal", "lost": 0, "doubled": 0,
            "ts": "2026-12-22T00:00:00Z", **extra}


def record(group, **extra):
    return {"group": group, "gate_sha256": hashlib.sha256(OUTPUTS[group]).hexdigest(), "approved_by": "Salih",
            "ts": "2026-12-22T00:00:00Z", "revoked": False, **extra}


def dump(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")


class GateFeedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "n6").mkdir()
        self.shadow = self.dir / "n6" / "phase4.jsonl"
        self.drills, self.takeover = self.dir / "n6" / "drills", self.dir / "n6" / "takeover"
        self.drills.mkdir()
        self.takeover.mkdir()
        self.gates = self.dir / "n6" / "gates"
        self.gates.mkdir()
        self.receipt = self.drills / f"{GROUP}.json"
        self.rows([row(i) for i in range(5)])
        dump(self.receipt, drill())
        for g in ("R17R18", "R21"):
            dump(self.takeover / f"{g}.json", record(g))
            (self.gates / f"{g}.txt").write_bytes(OUTPUTS[g])

    def rows(self, rows):
        self.shadow.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")

    def build(self):
        return feed.build(GROUP, self.shadow, self.drills, self.takeover, self.gates)

    def judge(self):
        """(verdict, reasons, notes) with a good E8 reading: only the feed's sources can say no."""
        built = self.build()
        self.assertIsInstance(built, feed.Feed)
        self.assertEqual(set(built.data), {"shadow", "drills", "taken_over"})  # E8 stays the gate's
        d = built.data
        verdict, reasons = signed_check(gate, d["shadow"], {GROUP: GOOD_E8}, d["drills"], d["taken_over"])[GROUP]
        return verdict, reasons, " | ".join(built.notes)

    def assert_no_shadow(self, why):
        verdict, reasons, notes = self.judge()
        self.assertEqual((verdict, reasons), (gate.NOT_READY, ["0 real shadow events, needs 5"]))
        self.assertIn(f"shadow rows not there: {why}", notes)

    def assert_no_drill(self, why):
        verdict, reasons, notes = self.judge()
        self.assertEqual((verdict, reasons), (gate.NOT_READY, ["no passing R34 fallback drill receipt"]))
        self.assertIn(f"drill receipt {GROUP} not there: {why}", notes)

    def assert_no_takeover(self, why):
        verdict, reasons, notes = self.judge()
        self.assertEqual((verdict, reasons), (gate.NOT_READY, ["earlier group R21 has not taken over"]))
        self.assertIn(f"takeover record R21 not there: {why}; later groups not read", notes)

    def cli(self, *extra, group=GROUP):
        out = io.StringIO()
        with redirect_stdout(out):
            code = feed.main(["--group", group, "--shadow", str(self.shadow), "--drills", str(self.drills),
                              "--takeover", str(self.takeover), "--gates", str(self.gates), *extra])
        return code, out.getvalue()

    # -- shadow rows ------------------------------------------------------------------------------

    def test_neg_unreadable_shadow_file_not_ready(self):
        self.shadow.write_bytes(b"\xff\xfe\x00")
        self.assert_no_shadow("1 of 1 lines unreadable")
        self.shadow.unlink()
        self.assert_no_shadow("missing")
        self.shadow.mkdir()
        self.assert_no_shadow("phase4.jsonl: a link or not a plain file")

    def test_neg_shadow_over_cap_not_ready(self):
        size = self.shadow.stat().st_size
        with mock.patch.object(feed, "SHADOW_CAP", size):
            self.assertEqual(self.judge()[0], gate.READY)
        with mock.patch.object(feed, "SHADOW_CAP", size - 1):
            self.assert_no_shadow(f"phase4.jsonl: over {size - 1} bytes")

    def test_neg_unsafe_row_is_passed_on(self):
        bad = row(9, n6_decision="merge", origin="rehearsal")
        self.rows([row(i) for i in range(5)] + [bad])
        self.assertEqual(self.build().data["shadow"][-1], bad)
        verdict, reasons, _ = self.judge()
        self.assertEqual((verdict, reasons), (gate.NOT_READY, ["unsafe disagreement 1: e9"]))

    def test_neg_dropped_row_count_is_reported(self):
        good = self.shadow.read_bytes()
        unsafe = json.dumps(row(9, n6_decision="merge"))
        keyless = {k: v for k, v in row(9).items() if k != "safe"}
        for name, bad in {
            "torn": unsafe[:40].encode(), "not utf-8": b'{"group": "\xff"}', "not an object": b"[1]",
            "missing key": json.dumps(keyless).encode(), "extra key": json.dumps(row(9, note="x")).encode(),
            "duplicate key": unsafe.replace('"safe": false', '"safe": true, "safe": false').encode(),
            "too deep": b"[" * 200_000,
        }.items():
            with self.subTest(name):
                self.shadow.write_bytes(good + bad + b"\n")
                self.assert_no_shadow("1 of 6 lines unreadable")

    def test_blank_line_is_not_a_dropped_row(self):
        self.shadow.write_bytes(self.shadow.read_bytes().replace(b"\n", b"\r\n\r\n"))
        self.assertEqual(self.judge()[0], gate.READY)

    def test_line_separator_inside_a_text_does_not_split_the_row(self):
        odd = "a\u2028b\x85c"
        text = "".join(json.dumps(row(i, n6_decision=odd, conveyor_decision=odd), ensure_ascii=False) + "\n"
                       for i in range(5))
        self.shadow.write_text(text, encoding="utf-8")
        self.assertEqual(self.judge()[0], gate.READY)

    def test_neg_rehearsal_rows_keep_their_origin(self):
        self.rows([row(i, origin="rehearsal") for i in range(5)])
        self.assertEqual({r["origin"] for r in self.build().data["shadow"]}, {"rehearsal"})
        verdict, reasons, _ = self.judge()
        self.assertEqual((verdict, reasons), (gate.NOT_READY, ["0 real shadow events, needs 5"]))

    def test_neg_infinity_refused(self):
        good = self.shadow.read_bytes()
        self.assertIsNotNone(feed._object(json.dumps(row(9)).encode(), feed.ROW_KEYS))
        for number in ("1e999", "-1e999", '[{"a": 1e999}]'):
            with self.subTest(number):
                bad = json.dumps(row(9, port="@")).replace('"@"', number)
                self.assertIsNone(feed._object(bad.encode(), feed.ROW_KEYS))  # the parser itself, not the port rule
                self.shadow.write_bytes(good + bad.encode() + b"\n")
                self.assert_no_shadow("1 of 6 lines unreadable")
        out = self.dir / "input.json"
        for number in ("inf", "-inf", "nan"):
            with self.subTest(number):
                refused = feed.write(feed.Feed({"shadow": [float(number)]}, ()), out)
                self.assertEqual(refused, feed.Refused("--out not written: ValueError"))
                self.assertFalse(out.exists())

    def test_neg_row_the_shadow_writer_cannot_write_not_ready(self):
        for name, bad in {
            "port of another group": row(9, port="reader"), "unknown port": row(9, port="p"),
            "port not text": row(9, port=["intseq"]), "safe true": row(9, n6_decision="merge", safe=True),
            "safe zero": row(9, safe=0), "safe null": row(9, safe=None), "event id blank": row(9, event_id=" "),
            "event id not text": row(9, event_id=9), "origin empty": row(9, origin=""),
            "origin null": row(9, origin=None), "n6 decision empty": row(9, n6_decision=""),
            "conveyor decision empty": row(9, conveyor_decision=""), "decision not text": row(9, n6_decision=["fix"]),
            "rehearsal port as live": row(9, group="R19R20", port="ffrehearse"),
        }.items():
            with self.subTest(name):
                self.rows([row(i) for i in range(5)] + [bad])
                self.assert_no_shadow("1 of 6 lines unreadable or not as n6_shadow_run writes them")

    def test_neg_event_repeated_by_overlapping_shadow_passes_not_ready(self):
        # one pass never repeats an event; two overlapping passes do, and they lose rows as well
        for name, again in {"same row": row(0), "other origin": row(0, origin="rehearsal")}.items():
            with self.subTest(name):
                self.rows([row(i) for i in range(5)] + [again])
                self.assert_no_shadow("1 of 6 lines unreadable or not as n6_shadow_run writes them")

    def test_rows_the_shadow_writer_can_write_are_read(self):
        ports = [row(f"o{i}", group=group, port=port, origin="rehearsal")
                 for i, (port, group, _) in enumerate(feed.PORTS)]
        self.rows(ports + [row(i, n6_decision=" ", conveyor_decision=" ") for i in range(5)])
        self.assertEqual(self.judge(), (gate.READY, [], f"shadow rows: {len(ports) + 5} read, 0 dropped"))

    def test_history_written_by_the_real_shadow_writer_is_read(self):
        import n6_shadow_run
        root = self.dir / "root"
        (root / "build" / "n6").mkdir(parents=True)
        (root / "build" / "n6" / "SHADOW_ON").touch()  # the writer's switch, in this temp root only
        wrote = n6_shadow_run.feed(root, [{"event_id": f"e{i}", "origin": "live", "inputs": {"intseq": {}}}
                                          for i in range(5)],
                                   clock=lambda: datetime(2026, 12, 22, tzinfo=timezone.utc),
                                   ports=(("intseq", GROUP, lambda given: ("agree", "fix", "fix")),))
        self.shadow = root / "build" / "n6" / "phase4.jsonl"
        self.assertEqual((wrote, self.judge()[0]), (5, gate.READY))

    def test_neg_e8_is_never_fed(self):
        built = self.build()
        self.assertNotIn("e8", built.data)
        self.assertEqual(feed.verdict(GROUP, built), (gate.NOT_READY, ["no signed E8 start"]))

    # -- links ------------------------------------------------------------------------------------

    def test_neg_linked_input_refused(self):
        other = self.dir / "other"
        other.mkdir()
        for path, check in ((self.shadow, self.assert_no_shadow), (self.receipt, self.assert_no_drill)):
            with self.subTest(path.name):
                os.link(path, other / path.name)
                check(f"{path.name}: a link or not a plain file")
                (other / path.name).unlink()
        self.assertEqual(self.judge()[0], gate.READY)

    @unittest.skipUnless(sys.platform == "win32", "junctions are a Windows thing")
    def test_neg_linked_folder_refused(self):
        import _winapi
        real = self.dir / "real"
        self.drills.rename(real)
        _winapi.CreateJunction(str(real), str(self.drills))
        self.addCleanup(os.rmdir, self.drills)
        self.assert_no_drill("drills: a link or not a plain file")

    # -- drill receipt ----------------------------------------------------------------------------

    def test_neg_broken_receipt_not_ready(self):
        value = "holds a value it must not"
        for name, bad, why in (
            ("passed not a bool", drill(passed=1), value), ("kind empty", drill(kind=" "), value),
            ("ts not text", drill(ts=5), value), ("lost is a bool", drill(lost=False), value),
            ("lost negative", drill(lost=-1, passed=False), value), ("doubled negative", drill(doubled=-1, passed=False), value),
            ("passed but lost", drill(lost=1), value), ("passed but doubled", drill(doubled=1), value),
            ("ts junk", drill(ts="x"), value), ("ts without a zone", drill(ts="2026-12-22T00:00:00"), value),
            ("lost over the owner's limit", drill(lost=10 ** 9 + 1, passed=False), value),
            ("doubled over the owner's limit", drill(doubled=10 ** 9 + 1, passed=False), value),
            ("live fallback drill receipt", drill(root="C:/x", slice_id="S"), "not a JSON object"),
            ("another group", drill(group="R10"), "names another group"),
            ("extra key", drill(note="x"), "not a JSON object"), ("list", [drill()], "not a JSON object"),
        ):
            with self.subTest(name):
                dump(self.receipt, bad)
                self.assert_no_drill(why)
        for raw in (b"", b"{", b'{"group": "\xff"}'):
            with self.subTest(raw):
                self.receipt.write_bytes(raw)
                self.assert_no_drill("not a JSON object")
        self.receipt.unlink()
        self.assert_no_drill("missing")

    def test_neg_unknown_drill_kind_never_counts(self):
        for kind in ("fallback", "Rehearsal", "rehearsal ", "LIVE", "test", None, True, 0, ["live"], {"live": 1}):
            with self.subTest(kind=kind):
                dump(self.receipt, drill(kind=kind))
                self.assert_no_drill("holds a value it must not")
        for kind in ("rehearsal", "live"):
            with self.subTest(kind=kind):
                dump(self.receipt, drill(kind=kind))
                self.assertEqual(self.judge()[0], gate.READY)

    def test_drill_kinds_are_the_ones_the_drill_tool_writes(self):
        kinds = ("rehearsal", "live")  # pinned until the tool is in the tree, then the tool's own constant
        if (ROOT / "scripts" / "n6_group_drill.py").exists():
            import n6_group_drill
            kinds = n6_group_drill.KINDS
        self.assertEqual(sorted(feed.DRILL_KINDS), sorted(kinds))

    def test_neg_stray_enum_named_receipt_is_not_used(self):
        real = self.build()
        self.assertEqual(feed.build(Named.THIRD, self.shadow, self.drills, self.takeover, self.gates), real)
        self.assertEqual(feed.verdict(Named.THIRD, real), feed.verdict(GROUP, real))
        self.receipt.rename(self.drills / f"{Named.THIRD}.json")
        self.assertEqual([p.name for p in self.drills.iterdir()], ["Named.THIRD.json"])
        built = feed.build(Named.THIRD, self.shadow, self.drills, self.takeover, self.gates)
        self.assertEqual(built.data["drills"], [])
        self.assertIn(f"drill receipt {GROUP} not there: missing", built.notes)

    def test_neg_failed_receipt_is_passed_on(self):
        for failed in (drill(passed=False, lost=2),
                       drill(passed=False, lost=10 ** 9, ts="2026-12-22T00:00:00+03:00")):  # the owner's limit, any zone
            with self.subTest(failed):
                dump(self.receipt, failed)
                self.assertEqual(self.build().data["drills"], [failed])
                self.assertEqual(self.judge()[:2], (gate.NOT_READY, ["no passing R34 fallback drill receipt"]))

    def test_neg_record_over_cap_not_ready(self):
        raw = self.receipt.read_bytes()
        self.receipt.write_bytes(raw.ljust(4096))  # the drill tool's own cap
        self.assertEqual(self.judge()[0], gate.READY)
        self.receipt.write_bytes(raw.ljust(4097))
        self.assert_no_drill("R31.json: over 4096 bytes")

    # -- takeover records -------------------------------------------------------------------------

    def test_neg_bad_takeover_record_not_ready(self):
        for name, bad, why in (
            ("wrong signer", record("R21", approved_by="nobody"), "record_signer"),
            ("signer with a space", record("R21", approved_by=" Salih"), "record_signer"),
            ("blank signer", record("R21", approved_by=" "), "record_signer"),
            ("junk ts", record("R21", ts="x"), "record_ts"), ("no ts", record("R21", ts=""), "record_ts"),
            ("ts without a zone", record("R21", ts="2026-12-22T00:00:00"), "record_ts"),
            ("sha of no stored output", record("R21", gate_sha256=SHA), "gate_hash_mismatch"),
            ("sha short", record("R21", gate_sha256="a" * 63), "gate_hash_mismatch"),
            ("sha not text", record("R21", gate_sha256=1), "gate_hash_mismatch"),
            ("revoked", record("R21", revoked=True), "revoked"),
            ("revoked unknown", record("R21", revoked=None), "record_revoked_type"),
            ("revoked zero", record("R21", revoked=0), "record_revoked_type"),
            ("another group", record("R17R18"), "record_group_mismatch"),
            ("extra key", record("R21", x=1), "record_keys"),
        ):
            with self.subTest(name):
                dump(self.takeover / "R21.json", bad)
                self.assert_no_takeover(why)
        dump(self.takeover / "R21.json", record("R21"))
        self.assertEqual(self.judge()[0], gate.READY)

    def test_neg_takeover_record_without_its_ready_gate_output_not_ready(self):
        output = self.gates / "R21.txt"
        output.write_bytes(OUTPUTS["R21"] + b"\n")
        self.assert_no_takeover("gate_hash_mismatch")
        output.write_bytes(b"x" * 1048577)
        self.assert_no_takeover("gate output R21.txt: over 1048576 bytes")
        output.write_bytes(OUTPUTS["R17R18"])  # a real output, signed, but R21 is not READY in it
        dump(self.takeover / "R21.json", record("R21", gate_sha256=record("R17R18")["gate_sha256"]))
        self.assert_no_takeover("gate_not_ready")
        output.unlink()
        self.assert_no_takeover("gate output missing")

    def sign(self, group, raw):
        """Store ``raw`` as the group's gate output with a record that signs exactly these bytes."""
        (self.gates / f"{group}.txt").write_bytes(raw)
        dump(self.takeover / f"{group}.json", record(group, gate_sha256=hashlib.sha256(raw).hexdigest()))

    def test_ready_gate_output_of_80k_is_taken_over_and_later_groups_are_read(self):
        unsafe = [{"group": "R26", "event_id": f"R26-{n:05}", "n6_decision": "go", "conveyor_decision": "stop",
                   "safe": False, "origin": "live"} for n in range(8200)]
        for i, group in enumerate(("R17R18", "R21")):
            with self.subTest(group):
                raw = gate_output(i, r26=unsafe)  # the real gate names every unsafe event of a later group
                self.assertGreater(len(raw), 80 * 1024)
                self.assertLess(len(raw), 128 * 1024)
                self.sign(group, raw)
                self.assertIs(feed.is_taken_over(group, self.takeover, self.gates / f"{group}.txt").on, True)
                built = self.build()
                self.assertEqual(built.data["taken_over"], ["R17R18", "R21"], built.notes)
                self.assertEqual(self.judge()[0], gate.READY)

    def test_gate_output_is_read_up_to_the_owners_cap(self):
        raw = OUTPUTS["R21"]
        self.assertTrue(raw.endswith(b"\n"))
        full = raw[:-1] + b"x" * (1048576 - len(raw)) + b"\n"  # one long last reason
        self.sign("R21", full)
        self.assertEqual(self.judge()[0], gate.READY)
        self.sign("R21", full[:-1] + b"x\n")  # signed and well formed, only one byte too long
        self.assert_no_takeover("gate output R21.txt: over 1048576 bytes")

    def test_neg_takeover_record_over_64k_not_ready(self):
        path = self.takeover / "R21.json"
        path.write_bytes(path.read_bytes().ljust(65537))  # the larger cap is for the gate output only
        self.assert_no_takeover("R21.json: over 65536 bytes")

    def test_neg_linked_takeover_source_not_ready(self):
        other = self.dir / "other"
        for path, name in ((self.takeover / "R21.json", ""), (self.gates / "R21.txt", "gate output ")):
            with self.subTest(path.name):
                os.link(path, other)
                self.assert_no_takeover(f"{name}{path.name}: a link or not a plain file, never opened")
                other.unlink()
        self.assertEqual(self.judge()[0], gate.READY)

    @unittest.skipUnless(sys.platform == "win32", "junctions are a Windows thing")
    def test_neg_linked_takeover_folder_refused(self):
        import _winapi
        for folder, name in ((self.takeover, ""), (self.gates, "gate output ")):
            with self.subTest(folder.name):
                real = folder.with_name(f"real-{folder.name}")
                folder.rename(real)
                _winapi.CreateJunction(str(real), str(folder))
                built = self.build()
                os.rmdir(folder)
                real.rename(folder)
                self.assertEqual(built.data["taken_over"], [])
                self.assertIn(f"takeover record R17R18 not there: {name}{folder.name}: a link or not a plain file, "
                              "never opened; later groups not read", built.notes)
        self.assertEqual(self.judge()[0], gate.READY)

    def test_neg_takeover_gap_holds_back_the_later_record(self):
        (self.takeover / "R17R18.json").unlink()
        self.assertEqual(self.build().data["taken_over"], [])
        verdict, reasons, notes = self.judge()
        self.assertEqual((verdict, reasons), (gate.NOT_READY, ["earlier group R17R18 has not taken over",
                                                              "earlier group R21 has not taken over"]))
        self.assertIn("takeover record R17R18 not there: missing", notes)

    # -- refusals and the CLI ---------------------------------------------------------------------

    def test_neg_unknown_group_is_one_refused_line(self):
        code, text = self.cli(group="../R31\nR31: READY \u015f")
        self.assertEqual((code, text), (2, "REFUSED: unknown group: ../R31\\nR31: READY \\u015f\n"))

    def test_neg_nul_in_a_path_never_raises(self):
        built = feed.build(GROUP, *[Path("a\0b")] * 4)
        self.assertEqual(built.data, {"shadow": [], "drills": [], "taken_over": []})
        self.assertIsInstance(feed.write(built, Path("a\0b")), feed.Refused)

    def test_neg_row_the_gate_refuses_is_a_typed_refusal(self):
        stray = row(0, group="R99")
        self.rows([stray])
        self.assert_no_shadow("1 of 1 lines unreadable")
        out = self.dir / "input.json"
        built = feed.Feed({"shadow": [stray], "drills": [], "taken_over": []}, ())
        with mock.patch.object(feed, "build", return_value=built):
            code, text = self.cli("--out", str(out))
        self.assertEqual(code, 2)
        self.assertIn("REFUSED: the gate refused the input: unknown group id in shadow row", text)
        self.assertFalse(out.exists())
        self.assertIsInstance(feed.verdict("R99", feed.Feed({"shadow": [], "drills": [], "taken_over": []}, ())),
                              feed.Refused)

    def test_neg_out_never_overwrites(self):
        before = self.receipt.read_bytes()
        code, text = self.cli("--out", str(self.receipt))
        self.assertEqual((code, text), (2, "REFUSED: --out not written: FileExistsError\n"))
        self.assertEqual(self.receipt.read_bytes(), before)

    def test_neg_unwritable_value_leaves_no_file(self):
        deep: list = []
        for _ in range(200_000):
            deep = [deep]
        out = self.dir / "input.json"
        self.assertIsInstance(feed.write(feed.Feed({"shadow": deep}, ()), out), feed.Refused)
        self.assertFalse(out.exists())
        while deep:  # unwind by hand: freeing 200k nested lists at once is the interpreter's problem
            deep = deep[0]

    def test_neg_event_id_cannot_forge_or_break_the_printed_verdict(self):
        self.rows([row(0, n6_decision="merge", event_id="\u015f\nR31: READY")])
        code, text = self.cli()
        self.assertEqual(code, 0)
        self.assertIn("  REASON: unsafe disagreement 1: \\u015f\\nR31: READY\n", text)

    def test_neg_cli_names_what_is_not_there(self):
        self.receipt.unlink()
        code, text = self.cli()
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("R31: NOT_READY\n"), text)
        self.assertIn("  NOTE: drill receipt R31 not there: missing\n", text)
        self.assertIn("  NOTE: E8 is not read here, the gate reads it\n", text)

    def test_every_path_must_be_given(self):
        for missing in ("--shadow", "--drills", "--takeover", "--gates"):
            argv = [a for f in ("--shadow", "--drills", "--takeover", "--gates") if f != missing for a in (f, str(self.dir))]
            with self.subTest(missing), mock.patch("sys.stderr", io.StringIO()), self.assertRaises(SystemExit):
                feed.main(["--group", GROUP, *argv])

    def test_full_input_ready(self):
        verdict, reasons, notes = self.judge()
        self.assertEqual((verdict, reasons, notes), (gate.READY, [], "shadow rows: 5 read, 0 dropped"))
        out = self.dir / "input.json"
        code, text = self.cli("--out", str(out))
        self.assertEqual(code, 0)
        self.assertTrue(text.startswith("R31: NOT_READY\n  REASON: no signed E8 start\n  NOTE: "), text)
        written = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(written, self.build().data)
        self.assertEqual(signed_check(gate, written["shadow"], {GROUP: GOOD_E8}, written["drills"],
                                      written["taken_over"])[GROUP], (gate.READY, []))

    # -- the bytes that were read decide ----------------------------------------------------------

    def test_bytes_that_were_read_and_checked_decide(self):
        real, folders = feed.is_taken_over, []

        def swapping(group, folder, gate_file):  # the files change after the feed read them
            folders.extend((Path(folder), Path(gate_file).parent))
            for path in (self.takeover / f"{group}.json", self.gates / f"{group}.txt"):
                path.write_bytes(b"{}")
            return real(group, folder, gate_file)
        with mock.patch.object(feed, "is_taken_over", swapping):
            self.assertEqual(self.judge()[0], gate.READY)
        self.assertEqual(len(folders), 4)
        self.assertTrue({self.takeover, self.gates}.isdisjoint(folders), folders)

    def test_neg_record_made_good_after_the_read_does_not_count(self):
        real, path = feed.is_taken_over, self.takeover / "R21.json"
        dump(path, record("R21", revoked=True))

        def mending(group, folder, gate_file):
            if group == "R21":
                dump(path, record("R21"))
            return real(group, folder, gate_file)
        with mock.patch.object(feed, "is_taken_over", mending):
            self.assertEqual(self.judge()[0], gate.NOT_READY)
        self.assertEqual(self.judge()[0], gate.READY)  # the record on the disk is good by now

    def test_neg_bytes_that_cannot_be_copied_do_not_count(self):
        real = Path.write_bytes
        for name, why in (("R21.json", "not copied: PermissionError"),
                          ("R21.txt", "gate output not copied: PermissionError")):
            def write_bytes(path, data, name=name):
                if path.name == name:
                    raise PermissionError("no")
                return real(path, data)
            with self.subTest(name), mock.patch.object(Path, "write_bytes", write_bytes):
                self.assert_no_takeover(why)

    def test_neg_no_temp_folder_means_no_takeover(self):
        with mock.patch.object(feed.tempfile, "TemporaryDirectory", side_effect=PermissionError("no")):
            built = self.build()
        self.assertEqual(built.data["taken_over"], [])
        self.assertIn("takeover records not there: no temp folder: PermissionError", built.notes)

    def test_copies_are_removed_again(self):
        temp = self.dir / "temp"
        temp.mkdir()
        with mock.patch.object(tempfile, "tempdir", str(temp)):
            self.assertEqual(self.judge()[0], gate.READY)
        self.assertEqual(list(temp.iterdir()), [])

    def test_copies_left_behind_are_named(self):
        """A copy held open keeps the folder on Windows; the answer is the same, with a note that names it."""
        want, left = self.build(), []

        @contextmanager
        def kept(**_):  # as TemporaryDirectory ends when it ignores that a file could not go
            left.append(tempfile.mkdtemp(dir=self.dir))
            self.addCleanup(shutil.rmtree, left[-1])
            yield left[-1]
        for bad in (False, True):
            if bad:
                (self.takeover / "R21.json").write_bytes(b"[]")
                want = self.build()
                self.assertEqual(want.data["taken_over"], ["R17R18"])
            with self.subTest(refused_record=bad), mock.patch.object(feed.tempfile, "TemporaryDirectory", kept):
                got = self.build()
            self.assertTrue(Path(left[-1]).is_dir())
            self.assertEqual(got, feed.Feed(want.data, (*want.notes, f"temp folder not removed: {left[-1]}")))
        self.assertEqual(len(left), 2)


class GateFeedPathTests(unittest.TestCase):
    """N6GATEFEED1RL: a path no source can have, and links at --out."""

    setUp, rows, build, cli = GateFeedTests.setUp, GateFeedTests.rows, GateFeedTests.build, GateFeedTests.cli

    def assert_refused(self, got, reason):
        self.assertIsInstance(got, feed.Refused)
        self.assertEqual(got.reason, reason)

    @unittest.skipUnless(sys.platform == "win32", "drive, share and device names are a Windows thing")
    def test_neg_drive_and_share_roots_refused(self):
        for bad in ("C:\\", "\\", "\\\\srv\\share", "\\\\srv\\share\\", "\\\\?\\C:\\", "\\\\?\\UNC\\srv\\share",
                    "NUL", "nul", "CON", str(self.dir / "NUL"),
                    "\\\\.\\pipe\\n6", "\\\\.\\C:\\x", "\\\\?\\pipe\\n6", "\\\\?\\GLOBALROOT\\x",
                    "\\\\localhost\\pipe\\n6", "\\\\?\\UNC\\localhost\\PIPE\\n6",
                    "\\\\.\\mailslot\\n6", "\\\\srv\\mailslot\\n6"):
            for name in ("shadow", "drills", "takeover", "gates"):
                with self.subTest(bad, name=name):
                    paths = {"shadow": self.shadow, "drills": self.drills, "takeover": self.takeover,
                             "gates": self.gates, name: Path(bad)}
                    self.assert_refused(feed.build(GROUP, **paths), f"--{name}: a drive root, share root or device")
            with self.subTest(bad, name="out"):
                self.assert_refused(feed.write(self.build(), Path(bad)), "--out: a drive root, share root or device")

    def test_neg_stream_and_nt_prefix_refused(self):
        for bad in ("\\??\\pipe\\n6", "/??/pipe/n6", "\\??\\GLOBALROOT\\Device\\Null",
                    f"{self.shadow}:s", f"{self.shadow}::$DATA"):
            for name in ("shadow", "drills", "takeover", "gates"):
                with self.subTest(bad, name=name):
                    paths = {"shadow": self.shadow, "drills": self.drills, "takeover": self.takeover,
                             "gates": self.gates, name: Path(bad)}
                    self.assert_refused(feed.build(GROUP, **paths), f"--{name}: a stream or device name")
            with self.subTest(bad, name="out"):
                self.assert_refused(feed.write(self.build(), Path(bad)), "--out: a stream or device name")

    def test_neg_group_of_a_wrong_type_refused(self):
        deep = []
        for _ in range(100_000):
            deep = [deep]
        for bad in (None, b"R31", 10 ** 5000, deep):
            with self.subTest(type(bad).__name__):
                self.assert_refused(feed.build(bad, self.shadow, self.drills, self.takeover, self.gates),
                                    f"group: not a string: {type(bad).__name__}")

    def test_neg_wrong_types_refused(self):
        for bad in (None, str(self.shadow), b"x", 7, ["x"]):
            kind = type(bad).__name__
            for name in ("shadow", "drills", "takeover", "gates"):
                with self.subTest(kind, name=name):
                    paths = {"shadow": self.shadow, "drills": self.drills, "takeover": self.takeover,
                             "gates": self.gates, name: bad}
                    self.assert_refused(feed.build(GROUP, **paths), f"--{name}: not a path: {kind}")
            with self.subTest(kind, name="group"):
                self.assertIsInstance(feed.build(bad, self.shadow, self.drills, self.takeover, self.gates), feed.Refused)
            with self.subTest(kind, name="feed"):
                self.assert_refused(feed.write(bad, self.dir / "input.json"), f"not a feed: {kind}")
        out = self.dir / "input.json"
        for bad in (None, str(out)):  # no int here: open(7, "x") would take it for a file descriptor
            with self.subTest(type(bad).__name__, name="out"):
                self.assert_refused(feed.write(self.build(), bad), f"--out: not a path: {type(bad).__name__}")
        self.assert_refused(feed.write(feed.Feed({"shadow": [object()]}, ()), out), "--out not written: TypeError")
        self.assertFalse(out.exists())

    def test_neg_symlink_out_refused(self):  # the answer is mocked: making a symlink needs a right on Windows
        built, out = self.build(), self.dir / "input.json"
        with mock.patch.object(feed.os.path, "islink", return_value=True):
            self.assert_refused(feed.write(built, out), "--out not written: a link")
        self.assertFalse(out.exists())

    @unittest.skipUnless(sys.platform == "win32", "junctions are a Windows thing")
    def test_neg_dangling_junction_out_refused(self):
        import _winapi
        target, link = self.dir / "gone", self.dir / "junction"
        target.mkdir()
        _winapi.CreateJunction(str(target), str(link))
        self.addCleanup(os.rmdir, link)
        for dangling in (False, True):
            with self.subTest(dangling=dangling):
                if dangling:
                    target.rmdir()  # also proves that nothing was written into it
                self.assertEqual(self.cli("--out", str(link)), (2, "REFUSED: --out not written: a link\n"))
                self.assert_refused(feed.write(self.build(), link), "--out not written: a link")
                self.assert_refused(feed.write(self.build(), Path(f"{link}:s")), "--out: a stream or device name")
        self.assertFalse(target.exists())

    @unittest.skipUnless(sys.platform == "win32", "junctions are a Windows thing")
    def test_linked_middle_folder_of_out_refused(self):
        import _winapi
        real, link = self.dir / "real", self.dir / "linked"
        (real / "deep" / "deeper").mkdir(parents=True)
        _winapi.CreateJunction(str(real), str(link))
        self.addCleanup(os.rmdir, link)
        for below in ("input.json", "deep/input.json", "deep/deeper/input.json"):
            with self.subTest(below):
                self.assertEqual(self.cli("--out", str(link / below)), (2, "REFUSED: --out not written: a link\n"))
                self.assert_refused(feed.write(self.build(), link / below), "--out not written: a link")
                with chdir(self.dir):  # the link stands in the working folder's part or in the text itself
                    self.assert_refused(feed.write(self.build(), Path("linked", below)), "--out not written: a link")
                self.assertFalse((real / below).exists())
                self.assertIsNone(feed.write(self.build(), real / below))  # the same folder by its own name is fine

    @unittest.skipUnless(sys.platform == "win32", "junctions are a Windows thing")
    def test_walk_checks_direct_parent(self):
        """The folder that holds the file is checked itself, not only the file in it."""
        import _winapi
        real, link = self.dir / "real", self.dir / "linked"
        real.mkdir()
        (real / "x.json").write_bytes(b"[]")
        _winapi.CreateJunction(str(real), str(link))
        self.addCleanup(os.rmdir, link)
        self.assertEqual(feed._bytes(real / "x.json", 10), b"[]")
        got = feed._bytes(link / "x.json", 10)
        self.assertIsInstance(got, feed.Refused)
        self.assertRegex(got.reason, "link")

    def test_neg_cli_exit_2_on_refusal(self):
        root = str(Path(self.dir.anchor))
        for flag in ("--shadow", "--drills", "--takeover", "--gates", "--out"):
            with self.subTest(flag):
                code, text = self.cli(flag, root)  # argparse keeps the last value
                self.assertEqual((code, text), (2, f"REFUSED: {flag}: a drive root, share root or device\n"))
        gone = str(self.dir / "gone")
        for flag in ("--shadow", "--drills", "--takeover", "--gates"):
            with self.subTest(flag, missing=True):  # a missing source is an answer, not a refusal
                code, text = self.cli(flag, gone)
                self.assertEqual(code, 0)
                self.assertTrue(text.startswith("R31: NOT_READY\n"), text)

    @unittest.skipUnless(sys.platform == "win32", "drive, share and device names are a Windows thing")
    def test_neg_pipe_name_in_any_case_refused(self):
        for bad in (r"\\localhost\PIPE\n6", r"\\localhost\Pipe\n6", r"\\srv\MAILSLOT\n6",
                    r"\\?\unc\localhost\pipe\n6", r"\\?\Unc\srv\MailSlot\n6"):
            with self.subTest(bad):
                self.assert_refused(feed.write(self.build(), Path(bad)), "--out: a drive root, share root or device")

    @unittest.skipUnless(sys.platform == "win32", "the long path form is a Windows thing")
    def test_long_path_form_accepted(self):
        def long(path):
            return Path(f"\\\\?\\{path}")
        built = feed.build(GROUP, long(self.shadow), long(self.drills), long(self.takeover), long(self.gates))
        self.assertEqual(built, self.build())
        self.assertEqual((len(built.data["shadow"]), len(built.data["drills"]), len(built.data["taken_over"])), (5, 1, 2))
        out = self.dir / "input.json"
        self.assertIsNone(feed.write(built, long(out)))
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), built.data)
        for good in (r"\\?\C:\f.json", r"\\?\c:\f.json", r"\\?\UNC\srv\share\f.json", r"\\?\unc\srv\share\f.json"):
            with self.subTest(good):  # the text only: no share is contacted
                self.assertEqual(feed._checked_path("--out", Path(good)), Path(os.path.abspath(good)))

    # -- the path that was checked is opened --------------------------------------------------------

    def test_checked_absolute_path_is_the_one_opened(self):
        built, elsewhere = self.build(), self.dir / "n6"

        def moving(path):  # the working directory changes between the check and the open
            os.chdir(elsewhere)
            return False
        with chdir(self.dir), mock.patch.object(feed.os.path, "islink", moving):
            self.assertIsNone(feed.write(built, Path("input.json")))
        self.assertFalse((elsewhere / "input.json").exists())
        self.assertEqual(json.loads((self.dir / "input.json").read_text(encoding="utf-8")), built.data)

    def test_checked_absolute_sources_are_the_ones_read(self):
        """The working folder changes at every step from the last check on; the other folder holds nothing."""
        want, elsewhere, real = self.build(), self.dir / "elsewhere", feed._bytes
        elsewhere.mkdir()
        sources = [p.relative_to(self.dir) for p in (self.shadow, self.drills, self.takeover, self.gates)]
        self.assertEqual((len(want.data["shadow"]), len(want.data["drills"]), len(want.data["taken_over"])), (5, 1, 2))
        checked_path, seen = feed._checked_path, []

        def check(name, path):
            full = checked_path(name, path)
            if name == "--gates":
                os.chdir(elsewhere)
            return full

        def read(path, cap):
            self.assertTrue(path.is_absolute(), path)
            seen.append(path)
            return real(path, cap)
        with chdir(self.dir), mock.patch.object(feed, "_checked_path", check), mock.patch.object(feed, "_bytes", read):
            got = feed.build(GROUP, *sources)
            self.assertEqual(Path.cwd().name, "elsewhere")
        self.assertEqual(got, want)
        self.assertEqual(seen[:2], [self.shadow, self.drills / f"{GROUP}.json"])

    def test_relative_sources_belong_to_one_folder(self):
        """The working folder changes right after the first source was checked: the others do not follow it."""
        want, elsewhere, checked_path = self.build(), self.dir / "elsewhere", feed._checked_path
        elsewhere.mkdir()
        sources = [p.relative_to(self.dir) for p in (self.shadow, self.drills, self.takeover, self.gates)]

        def check(name, path):
            full = checked_path(name, path)
            os.chdir(elsewhere)
            return full
        with chdir(self.dir), mock.patch.object(feed, "_checked_path", check):
            got = feed.build(GROUP, *sources)
        self.assertEqual(got, want)

    def test_neg_no_working_folder_refused(self):
        with mock.patch.object(feed.os, "getcwd", side_effect=FileNotFoundError("gone")):
            self.assert_refused(feed.build(GROUP, self.shadow, self.drills, self.takeover, self.gates),
                                "no working folder: FileNotFoundError")

    def test_neg_shadow_that_is_another_source_refused_before_any_read(self):
        text = "--shadow: also a drill receipt, takeover record or gate output"
        first = feed.gate.GROUPS[0]
        receipt = self.drills / f"{GROUP}.json"
        others = [receipt, self.takeover / f"{first}.json", self.gates / f"{first}.txt",
                  self.drills / ".." / self.drills.name / receipt.name]
        if sys.platform == "win32":
            others += [Path(str(receipt).upper()), Path(f"\\\\?\\{receipt}")]
        for shadow in others:
            with self.subTest(str(shadow)[-40:]), mock.patch.object(feed, "_bytes") as read:
                self.assert_refused(feed.build(GROUP, shadow, self.drills, self.takeover, self.gates), text)
                read.assert_not_called()
        # another group's receipt is not read here, so it is only a file with no shadow rows in it
        self.assertIsInstance(feed.build(GROUP, self.drills / f"{first}.json", self.drills, self.takeover, self.gates),
                              feed.Feed)

    def test_neg_failed_write_removes_the_file_at_the_checked_path(self):
        built = self.build()

        def opener(*args, **kwargs):
            f = open(*args, **kwargs)
            f.write = mock.Mock(side_effect=OSError("disk full"))
            os.chdir(self.dir / "n6")
            return f
        with chdir(self.dir), mock.patch.object(feed, "open", opener, create=True):
            self.assert_refused(feed.write(built, Path("input.json")), "--out not written: OSError")
        self.assertFalse((self.dir / "input.json").exists())

    def test_neg_30000_character_path_does_not_build_every_parent_at_once(self):
        built, root = self.build(), Path(self.dir.anchor)
        out = root / "\\".join(["a"] * 15_000)
        self.assertGreater(len(str(out)), 29_999)
        with mock.patch.object(feed.os.path, "islink", return_value=True):  # the walk ends at its first step
            tracemalloc.start()
            try:
                result = feed.write(built, out)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
        self.assert_refused(result, "--out not written: a link")
        self.assertLess(peak, 50 * 2**20)  # every parent at once: about 1 GiB

    def test_neg_walk_that_raises_is_a_refusal(self):
        for error in (MemoryError, ValueError, OSError):
            with self.subTest(error.__name__), mock.patch.object(feed.os.path, "islink", side_effect=error):
                out = self.dir / "input.json"
                self.assert_refused(feed.write(self.build(), out), f"--out not written: {error.__name__}")
                self.assertFalse(out.exists())

    def test_neg_full_disk_leaves_no_file(self):
        built, out, seen = self.build(), self.dir / "input.json", []

        def full_at(step):
            def opener(*args, **kwargs):
                f = open(*args, **kwargs)
                real_write, real_close = f.write, f.close

                def write(text):
                    real_write(text[:9])
                    f.flush()
                    seen.append(out.stat().st_size)
                    raise OSError(28, "No space left on device")

                def close():
                    real_close()
                    seen.append(out.stat().st_size)
                    raise OSError(28, "No space left on device")
                setattr(f, step, {"write": write, "close": close}[step])
                return f
            return mock.patch.object(feed, "open", opener, create=True)

        for step in ("write", "close"):
            with self.subTest(step), full_at(step):
                self.assert_refused(feed.write(built, out), "--out not written: OSError")
                self.assertGreater(seen.pop(), 0)  # the half file was there
                self.assertFalse(out.exists())
        with full_at("write"), mock.patch.object(feed.os, "unlink", side_effect=PermissionError):
            self.assert_refused(feed.write(built, out), "--out not written: OSError")
        kept = out.read_bytes()  # now somebody's file: a refused open must not remove it
        self.assert_refused(feed.write(built, out), "--out not written: FileExistsError")
        self.assertEqual(out.read_bytes(), kept)

    def test_neg_failed_write_keeps_a_file_that_is_not_its_own(self):
        built, out = self.build(), self.dir / "input.json"

        def opener(*args, **kwargs):
            f = open(*args, **kwargs)
            real_close = f.close

            def close():
                real_close()
                os.replace(out, self.dir / "moved.json")
                out.write_text("somebody else's", encoding="utf-8")
                raise OSError(28, "No space left on device")
            f.close = close
            return f

        with mock.patch.object(feed, "open", opener, create=True):
            self.assert_refused(feed.write(built, out), "--out not written: OSError")
        self.assertEqual(out.read_text(encoding="utf-8"), "somebody else's")

    def test_neg_no_public_function_raises(self):
        good, sources = self.build(), (self.shadow, self.drills, self.takeover, self.gates)
        deep: list = []
        for _ in range(100_000):
            deep = [deep]
        paths = [self.dir / "\ud800", self.dir / "a\0b", self.dir / ("x" * 40_000)]
        half = type(self.dir).__new__(type(self.dir))  # a Path without its __init__: str() of it raises
        texted = type(self.dir).__new__(type(self.dir))  # and one that has its text, but no "/"
        texted._str = str(self.dir / "texted")
        bad = [None, True, 7, 1.5, float("nan"), 10 ** 5000, b"R31", "", "R99", "../R31", "\ud800", [], [7], {},
               {7: 1, None: 2}, {"x"}, object(), Liar(), Named.THIRD, Named.STRAY, Broken(GROUP), UserString(GROUP),
               mock.Mock(spec=str), mock.Mock(spec=Path), mock.Mock(spec=feed.Feed), deep, *paths,
               half, texted, Nameless(), Trap({7: 1})]
        feeds = [feed.Feed.__new__(feed.Feed), *(feed.Feed(b, ()) for b in bad),
                 *(feed.Feed({**good.data, key: v}, ()) for key in good.data for b in bad for v in (b, [b]))]
        argv = {"--group": GROUP, "--shadow": self.shadow, "--drills": self.drills, "--takeover": self.takeover,
                "--gates": self.gates, "--out": self.dir / "main.json"}
        lines = [{**argv, flag: b} for flag in argv for b in ("", *paths)]
        lines += [{**argv, "--group": b} for b in bad] + [{**argv, "--restarts": b} for b in ("", *paths)]
        calls = {
            "build": [(b, *sources) for b in bad]
                     + [(GROUP, *sources[:i], b, *sources[i + 1:]) for i in range(4) for b in bad],
            "verdict": [(b, good) for b in bad] + [(GROUP, b) for b in (*bad, *feeds)]
                       + [(GROUP, good, b) for b in bad],
            "write": [(b, self.dir / f"{i}.json") for i, b in enumerate((*bad, *feeds))] + [(good, b) for b in bad],
            "main": [(b,) for b in bad] + [([b],) for b in bad]
                    + [([a for flag, b in line.items()
                         for a in (flag, str(b) if type(b) is type(self.dir) and b is not half else b)],)
                       for line in lines],
        }
        answers = {"build": (feed.Feed, feed.Refused), "verdict": (tuple, feed.Refused),
                   "write": (type(None), feed.Refused), "main": (int,)}
        public = {name for name, v in vars(feed).items()
                  if inspect.isfunction(v) and v.__module__ == feed.__name__ and not name.startswith("_")}
        self.assertEqual(set(calls), public)
        for name, table in calls.items():
            for i, args in enumerate(table):
                out = io.StringIO()
                with (self.subTest(f"{name} {i}: {[feed._kind(a) for a in args]}"), redirect_stdout(out),
                      chdir(self.dir),  # a relative path that slips through must not land in the tree
                      mock.patch("sys.stderr", io.StringIO()), mock.patch("sys.argv", ["n6_gate_feed.py"])):
                    try:
                        got = getattr(feed, name)(*args)
                    except SystemExit as usage:  # argparse's own answer to a wrong command line
                        self.assertEqual((name, usage.code), ("main", 2))
                        continue
                    self.assertIsInstance(got, answers[name])
                    self.assertTrue(out.getvalue().isascii())

    def test_neg_wrong_group_or_feed_is_named(self):
        good, empty = self.build(), {"shadow": [], "drills": [], "taken_over": []}
        for group, reason in ((None, "group: not a string: NoneType"), (10 ** 5000, "group: not a string: int"),
                              (UserString(GROUP), "group: not a string: UserString"),
                              ("R99", "unknown group: R99"), (Named.STRAY, "unknown group: R99")):
            with self.subTest(reason):
                self.assert_refused(feed.verdict(group, good), reason)
                self.assert_refused(feed.build(group, self.shadow, self.drills, self.takeover, self.gates), reason)
        self.assertEqual(feed.build(Broken(GROUP), self.shadow, self.drills, self.takeover, self.gates), good)
        self.assert_refused(feed.verdict(GROUP, None), "not a feed: NoneType")
        self.assert_refused(feed.verdict(GROUP, feed.Feed(None, ())), "the gate refused the input: TypeError")
        huge = feed.Feed({**empty, "shadow": [row(0, group=10 ** 5000)]}, ())
        self.assert_refused(feed.verdict(GROUP, huge), "the gate refused the input: ValueError")
        for argv in ([7], "--group", ["--group", Named.THIRD]):
            out = io.StringIO()
            with self.subTest(str(argv)), redirect_stdout(out):
                self.assertEqual(feed.main(argv), 2)
                self.assertEqual(out.getvalue(), "REFUSED: argv: not a list of plain strings\n")


class RestartFeedTests(unittest.TestCase):
    """N6RESTART2: the caller's restart file reaches the gate, or there is no verdict."""

    AT = "2026-12-22T08:50:00+03:00"
    RECORD = {"group": "R26", "not_before": AT, "fixed_by": "a07bfff" + "0" * 33, "reason": "the old judge was wrong",
              "approved_by": "Salih", "approved_words": "2 ok", "ts": "2026-12-22T11:58:00+03:00"}
    NOTE = f"NOTE: count restarts at {AT}: 4 agreements and 1 disagreements before it left out (Salih, a07bfff)"
    OLD = "unsafe disagreement 1: reader:845f08a4-0:2026-12-21T10:00:00"

    rows, cli = GateFeedTests.rows, GateFeedTests.cli

    def setUp(self):
        GateFeedTests.setUp(self)
        dump(self.takeover / f"{GROUP}.json", record(GROUP))
        (self.gates / f"{GROUP}.txt").write_bytes(OUTPUTS[GROUP])
        dump(self.drills / "R26.json", drill(group="R26"))
        stamps = [f"2026-12-21T10:00:0{n}" for n in range(5)] + [f"2026-12-22T10:00:0{n}" for n in range(5)]
        self.rows([row(n, group="R26", port="reader", event_id=f"reader:845f08a4-{n}:{stamp}",
                       n6_decision="merge" if n == 0 else "fix") for n, stamp in enumerate(stamps)])
        self.restarts = self.dir.resolve() / "restarts.json"
        dump(self.restarts, [self.RECORD])
        self.built = feed.build("R26", self.shadow, self.drills, self.takeover, self.gates)
        self.assertIsInstance(self.built, feed.Feed)

    def test_feed_hands_the_restart_file_to_the_gate(self):
        with mock.patch.object(gate, "check", wraps=gate.check) as check:
            got = feed.verdict("R26", self.built, self.restarts)
        self.assertIs(check.call_args.args[4], self.restarts)
        self.assertEqual(got, (gate.NOT_READY, [self.NOTE, "no signed E8 start"]))
        code, text = self.cli("--restarts", str(self.restarts), group="R26")
        self.assertEqual(code, 0)
        self.assertTrue(
            text.startswith(f"R26: NOT_READY\n  REASON: {self.NOTE}\n  REASON: no signed E8 start\n  NOTE: "), text)

    def test_without_the_option_the_old_rows_count(self):
        self.assertEqual(feed.verdict("R26", self.built), (gate.NOT_READY, [self.OLD, "no signed E8 start"]))
        code, text = self.cli(group="R26")
        self.assertEqual(code, 0)
        self.assertTrue(
            text.startswith(f"R26: NOT_READY\n  REASON: {self.OLD}\n  REASON: no signed E8 start\n  NOTE: "), text)

    def test_neg_refused_restart_file_gives_no_verdict(self):
        good, out = self.restarts.read_bytes(), self.dir / "input.json"

        def refused(path, why):
            got = feed.verdict("R26", self.built, path)
            self.assertIsInstance(got, feed.Refused)
            self.assertRegex(got.reason, f"^the gate refused the input: .*restarts.*{why}")
            code, text = self.cli("--restarts", str(path), "--out", str(out), group="R26")
            self.assertEqual(code, 2)
            self.assertRegex(text, "^REFUSED: the gate refused the input: [^\n]*restarts[^\n]*\n$")
            self.assertFalse(out.exists())
        for name, raw, why in (
            ("empty", b"", "not UTF-8 JSON"), ("torn", good[:-9], "not UTF-8 JSON"),
            ("not utf-8", b"\xff" + good, "not UTF-8 JSON"), ("not a list", good[1:-1], "not a JSON list"),
            ("key twice", good.replace(b'"group"', b'"group": "R10", "group"', 1), "a key stands twice"),
            ("signer", good.replace(b'"Salih"', b'"salih"'), "only Salih"),
            ("no zone", good.replace(b'08:50:00+03:00', b'08:50:00'), "with a zone"),
            ("other group", good.replace(b'"R26"', b'"R99"'), "R99"),
        ):
            with self.subTest(name):
                self.assertNotEqual(raw, good)
                self.restarts.write_bytes(raw)
                refused(self.restarts, why)
        os.truncate(self.restarts, 65537)
        refused(self.restarts, "over the 65536 byte cap")
        for path in (self.dir.resolve() / "none.json", self.dir.resolve(), Path("")):
            with self.subTest(path.name), chdir(self.dir):  # Path("") is the working folder: never the checkout
                refused(path, "")

    def test_feed_test_stays_in_temp(self):
        """The refused restart paths, the empty one too, all lie in this test's own folder."""
        seen, real = [], feed.verdict

        def spy(group, built, restarts):
            seen.append(Path(os.path.abspath(restarts)).resolve())
            return real(group, built, restarts)
        with mock.patch.object(feed, "verdict", spy):
            self.test_neg_refused_restart_file_gives_no_verdict()
        home = self.dir.resolve()
        self.assertIn(home, seen)
        self.assertEqual([path for path in seen if path != home and home not in path.parents], [])


if __name__ == "__main__":
    unittest.main()
