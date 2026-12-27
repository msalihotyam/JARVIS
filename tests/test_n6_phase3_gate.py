"""The Phase 3 gate over packets the real producer writes in temp folders. No test opens build/n6/kpi.db."""
from __future__ import annotations

import contextlib
import copy
import functools
import hashlib
import importlib.util
import inspect
import json
import os
import random
import re
import shutil
import sqlite3
import stat
import sys
import tempfile
import unittest
import uuid
from collections.abc import Callable, Sequence
from dataclasses import fields as columns, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import n6_gate
from jarvis.n6_kpi import KpiRow, LimitedEvent, record, record_limited
from tests import test_n6_judge_pack as builder, test_n6_m6 as scorer
from tests.adversarial import HOSTILE_JSON, HOSTILE_PATH_PARTS, HOSTILE_TEXT, deep_json, each

ROOT = Path(__file__).resolve().parents[1]
pack = builder.pack
sys.modules["n6_judge_pack"] = pack  # the gate and the fixtures use one producer
_SPEC = importlib.util.spec_from_file_location("n6_phase3_gate", ROOT / "scripts" / "n6_phase3_gate.py")
assert _SPEC is not None and _SPEC.loader is not None
gate = importlib.util.module_from_spec(_SPEC)
sys.modules["n6_phase3_gate"] = gate
_SPEC.loader.exec_module(gate)

PINNED = gate.SET_PINNED_SHA
KIT = ROOT / "dev" / "n6" / "acceptance"
# N6P3SET1, 2026-12-24: the slices of the rule beside SET_PINNED_SHA, in the order of their first run.
RULE_IDS = tuple("""
    CROSSREV2 POLT1 POLT2 POLT4 POLT3 POLT5 FLAKELINT1RL-PS V21WINCLOCK1FIX3 CROSSREV3 XLSXRULE1 POLT1FIX
    POLT6-PS POLT5FIX AC7E2E1 XLSXRULE1FIX E7PACK1 E3NIGHT1 POLT5FIX2 V21WINCLOCK1FIX4 POLISHPACK2 POSTDOC1
    PDFVERIFY1 DOCXREAD1 DOCXEDIT1 DOCXVERIFY1 PDFVERIFY1FIX DOCXEDIT1FIX DOCXVERIFY1FIX FLAKERMTREE1 MOTIONMSG1
    MOTIONPAGE1 PDFVERIFY1FIX2 DOCXVERIFY1FIX2 DOCXREAD1FIX DOCXEDIT1FIX2 PDFVERIFY1FIX3 DOCXVERIFY1FIX3
    PK3MOTT1-PS PPTXREAD1FIX4 PPTXREAD1FIX5
""".split())
FILES = {"packet": "packet.md", "verdict1": "v1.json", "verdict2": "v2.json", "signature": "sig.json"}
DRILL = "- ROLLBACK DRILL passed (yes/no, by whom): "
ANSWER = "yes, live, approved by Salih, run by the orchestrator"
INDEX = "inputs.json"
SCORE = "m6_score.txt"
LIVE = "fallback_drill.json"
START = datetime(2026, 12, 23, 6, 30, tzinfo=timezone.utc)  # 09:30 in Salih's zone
SECOND = timedelta(seconds=1)
Rows = dict[tuple[str, str], KpiRow]
_REAL_REBUILD = gate._rebuild
_SEEN: dict[tuple[object, ...], object] = {}
# The checkout every packet here is built in, and the root that the record of the live drill names.
CHECKOUT = Path(tempfile.gettempdir()).resolve() / f"n6gate-{uuid.uuid4().hex}"
DRILL_RECORD = json.dumps(builder.DRILL | {"root": str(CHECKOUT)}).encode("ascii")


def _rebuild_once(files: dict[str, bytes], deny: builder.dora_screen.Deny) -> object:
    """The real rebuild, run once per distinct folder and deny list: most tests ask about the same ones."""
    version, shapes, words = deny
    key = (*sorted(files.items()), version, tuple(shape.pattern for shape in shapes), tuple(words))
    if key not in _SEEN:
        _SEEN[key] = _REAL_REBUILD(files, deny)
    return _SEEN[key]


def good_rows(ids: tuple[str, ...]) -> Rows:
    rows = {(sid, source): KpiRow(sid, source, True, 0, 1, 1000, 60.0, 0, builder.AT, origin="sweep")
            for sid in ids for source in ("n6", "conveyor")}
    for sid, passed in (("A", True), ("B", False), ("C", True)):
        rows[(sid, "n6")] = KpiRow(sid, "n6", passed, 0, 1, 1000, 60.0, 0, builder.AT, origin="live")
    return rows


def edit(sid: str, source: str = "n6", **fields: object) -> Callable[[Rows], None]:
    def change(rows: Rows) -> None:
        rows[(sid, source)] = replace(rows[(sid, source)], **fields)  # type: ignore[arg-type]
    return change


def outside(**fields: object) -> Callable[[Rows], None]:
    """One more n6 row, of a slice that is neither in the set nor an M6 scenario."""
    def change(rows: Rows) -> None:
        rows[("N6OUTSIDE1", "n6")] = replace(
            rows[(builder.IDS[0], "n6")], **{"slice_id": "N6OUTSIDE1", **fields})  # type: ignore[arg-type]
    return change


def ran(ended: datetime, sid: str = "N6OUTSIDE1", run: str = "run1") -> LimitedEvent:
    """One run of N6 itself that took an hour."""
    return LimitedEvent(sid, run, ended - timedelta(hours=1), ended, "PASS", "0123abcd")


def made(change: Callable[[Rows], object] = lambda rows: None, ids: tuple[str, ...] = builder.IDS,
         baseline: bool = True, score: bytes | None = builder.SCORE,
         runs: Sequence[LimitedEvent] = (), stored: Sequence[str] = (),
         drill: bytes | None = DRILL_RECORD) -> tuple[str, dict[str, bytes]]:
    """The packet and its inputs folder as the real command writes them, from these KPI rows and this score.
    ``stored``: SQL on the KPI database before the command reads it, for cells that no writer of ours makes."""
    root = CHECKOUT
    root.mkdir()
    try:
        builder._fixture(root, ids=ids, baseline=baseline)
        db = root / "build" / "n6" / "kpi.db"
        db.unlink()
        db.with_name(SCORE).unlink()
        if score is not None:
            db.with_name(SCORE).write_bytes(score)
        db.with_name(LIVE).unlink()
        if drill is not None:
            db.with_name(LIVE).write_bytes(drill)
        rows = good_rows(ids)
        change(rows)
        for row in rows.values():
            record(db, row)
        for event in runs:
            record_limited(db, event)
        with contextlib.closing(sqlite3.connect(db)) as c, c:
            for statement in stored:
                c.execute(statement)
        code, said = builder._main(root)
        if code != 0:
            raise AssertionError(said)
        packet = builder._packet(root)
        folder = packet.with_name(packet.name + ".inputs")
        return packet.read_bytes().decode("utf-8"), {p.name: p.read_bytes() for p in folder.iterdir()}
    finally:
        shutil.rmtree(root)


good = functools.cache(made)


def with_db(files: dict[str, bytes], change: Callable[[Path], object]) -> dict[str, bytes]:
    """These inputs with their kpi.db changed; reindex() then makes the folder agree with itself again."""
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp).resolve() / "kpi.db"
        db.write_bytes(files["kpi.db"])
        change(db)
        return {**files, "kpi.db": db.read_bytes()}


def with_sql(files: dict[str, bytes], *statements: str) -> dict[str, bytes]:
    def change(db: Path) -> None:
        with contextlib.closing(sqlite3.connect(db)) as c, c:
            for statement in statements:
                c.execute(statement)
    return with_db(files, change)


def answered(blank: str) -> str:
    if blank.count(f"\n{DRILL}____\n") != 1:
        raise AssertionError("the packet has no blank drill line")
    return blank.replace(f"\n{DRILL}____\n", f"\n{DRILL}{ANSWER}\n")


class Record(unittest.TestCase):
    """One complete record; every test breaks one thing. The fixture's set is the pinned one."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.blank, cls.files = good()
        cls.filled = answered(cls.blank)
        for name, value in (("SET_PINNED_SHA", hashlib.sha256(cls.files["acceptance_set.json"]).hexdigest()),
                            ("ROOT", CHECKOUT), ("_rebuild", _rebuild_once)):
            patch = mock.patch.object(gate, name, value)
            patch.start()
            cls.addClassCleanup(patch.stop)

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()
        gate._kept = None  # no answer of another test
        self.inputs = self.dir / "packet.md.inputs"
        self.inputs.mkdir()
        self.load(self.blank, self.files)

    def load(self, blank: str, files: dict[str, bytes]) -> None:
        for old in self.inputs.iterdir():
            old.unlink()
        for name, data in files.items():
            (self.inputs / name).write_bytes(data)
        self.fill(answered(blank))

    def fill(self, packet: str | bytes) -> None:
        """This packet, with three records that carry its own hash."""
        raw = packet if isinstance(packet, bytes) else packet.encode("utf-8")
        self.path("packet").write_bytes(raw)
        verdict = {"packet_sha256": hashlib.sha256(raw).hexdigest(), "judge": "orchestrator", "verdict": "pass",
                   "m6_false_pass": 0, "m9_false_pass": 0}
        self.records = {
            "verdict1": verdict, "verdict2": {**verdict, "judge": "codex"},
            "signature": {"packet_sha256": verdict["packet_sha256"], "verdict": "pass", "signed_by": "Salih",
                          "signed_at": "2026-01-01T00:00:00Z"}}
        for name in self.records:
            self.put(name)

    def reindex(self) -> None:
        (self.inputs / INDEX).write_text(json.dumps({
            p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in self.inputs.iterdir() if p.name != INDEX
        }), encoding="utf-8")

    def path(self, name: str) -> Path:
        return self.dir / FILES[name]

    def put(self, name: str, **changed: object) -> None:
        self.path(name).write_text(json.dumps({**self.records[name], **changed}), encoding="utf-8")

    def ask(self, inputs: Path | None = None) -> gate.Phase3:
        return gate.phase3_open(self.path("packet"), inputs or self.inputs,
                                [self.path("verdict1"), self.path("verdict2")], self.path("signature"))

    def off(self, reason: str, inputs: Path | None = None) -> None:
        result = self.ask(inputs)
        self.assertEqual((result.on, result.reason, result.packet_sha256), (False, reason, None))


class CompleteRecordTest(Record):
    def test_complete_record_opens(self) -> None:
        sha = hashlib.sha256(self.filled.encode("utf-8")).hexdigest()
        with mock.patch.object(gate, "_rebuild", _REAL_REBUILD):
            self.assertEqual(self.ask(), gate.Phase3(True, "signed", sha))
        self.assertTrue(self.ask())
        self.put("verdict2", judge="chatgpt")
        self.assertTrue(self.ask())

    def test_complete_record_without_a_baseline_opens(self) -> None:
        blank, files = made(baseline=False)
        self.assertIn("baseline.json.absent", files)
        self.load(blank, files)
        self.assertTrue(self.ask())

    def test_the_gate_builds_the_same_packet_again(self) -> None:
        deny = self.dir / "deny.json"
        deny.write_text(json.dumps({"version": 1, "shapes": [], "words": ["zorgword"]}), encoding="utf-8")
        with mock.patch.object(builder.dora_screen, "DENY_PATH", deny), \
                mock.patch.object(gate, "_rebuild", _REAL_REBUILD):
            blank, files = made(outside(slice_id="ZORGWORD1"))
            self.assertRegex(blank, r"OUTSIDE SET \(not counted\): A/n6 B/n6 C/n6; entries 4, .* deny screen: 1\n")
            self.assertNotIn("ZORGWORD1", blank)
            self.load(blank, files)
            sha = hashlib.sha256(answered(blank).encode("utf-8")).hexdigest()
            self.assertEqual(self.ask(), gate.Phase3(True, "signed", sha))
            _, other = made(outside(slice_id="ZORGWORD2"))  # another withheld row is another packet
            self.load(blank, other)
            self.assertFalse(self.ask())

    def test_a_refusal_is_falsy(self) -> None:
        self.path("packet").unlink()
        self.assertFalse(self.ask())

    def test_pins_are_the_repository_files(self) -> None:
        kit = ROOT / "dev" / "n6" / "acceptance"
        self.assertEqual(hashlib.sha256((kit / "acceptance_set.json").read_bytes()).hexdigest(), PINNED)
        expect = {s["id"]: s["expect"] for s in json.loads((kit / "m6" / "scenarios.json").read_bytes())["scenarios"]}
        self.assertEqual({sid: not text.startswith("BLOCKED") for sid, text in expect.items()}, gate.M6_PASSED)


class ShippedSetTest(unittest.TestCase):
    """The set in the repository, not the fixture's: N6P3SET1 filled its slice_ids once and nothing else."""

    def test_the_shipped_set_is_the_forty_slices_of_the_rule(self) -> None:
        raw = (KIT / "acceptance_set.json").read_bytes()
        ids = json.loads(raw)["slice_ids"]
        self.assertEqual((len(ids), len(set(ids))), (40, 40))
        self.assertEqual(tuple(ids), RULE_IDS)
        head, _, tail = raw.partition(b'"slice_ids":')
        self.assertEqual(tail, json.dumps(ids, separators=(",", ":")).encode("ascii") + b"}")
        empty = head + b'"slice_ids":[]}'  # version, limits and measures are the bytes that were shipped empty
        self.assertEqual(hashlib.sha256(empty).hexdigest(),
                         "c40a789df21d92c1206e4e20b6d0a5be4de12c72db8ae2ee814d42b8a86a4e86")

    def test_pin_sums_and_bytes_agree(self) -> None:
        sha = hashlib.sha256((KIT / "acceptance_set.json").read_bytes()).hexdigest()
        self.assertEqual(PINNED, sha)
        self.assertEqual((KIT / "SHA256SUMS").read_bytes(), f"{sha}  acceptance_set.json".encode("ascii"))


class PacketTest(Record):
    def test_neg_one_changed_byte_in_the_packet(self) -> None:
        raw, rng = self.filled.encode("utf-8"), random.Random(6)
        variants = [(f"byte {at}", raw[:at] + bytes([raw[at] ^ rng.randrange(1, 256)]) + raw[at + 1:])
                    for at in rng.sample(range(len(raw)), 200)]
        lines = raw.split(b"\n")
        for i, line in enumerate(lines[:-1]):
            rest = lines[:i] + lines[i + 1:]
            to = rng.choice([j for j in range(len(rest)) if j != i])
            for how, new in (("removed", rest), ("doubled", lines[:i] + lines[i:i + 1] + lines[i:]),
                             ("moved", rest[:to] + [line] + rest[to:])):
                if new != lines:  # a blank line moved beside a blank line
                    variants.append((f"line {i} {how}", b"\n".join(new)))
        self.assertGreater(len(variants), 200 + 2 * (len(lines) - 1))
        for name, changed in variants:
            with self.subTest(name):
                self.fill(changed)  # signed again: only the bytes can refuse it
                self.off("packet_text")

    def test_neg_case_block_removed_and_counts_lowered(self) -> None:
        forged, fewer = made(ids=builder.IDS[:2])
        for name, data in self.files.items():  # it even names the hashes of the full folder
            forged = forged.replace(hashlib.sha256(fewer[name]).hexdigest(), hashlib.sha256(data).hexdigest())
        self.assertNotIn(builder.IDS[2], forged)
        self.fill(answered(forged))
        self.off("packet_text")

    def test_neg_packet_of_other_records(self) -> None:
        _, files = made(edit("CASEA1", quota_tokens=999))
        for name, data in files.items():
            (self.inputs / name).write_bytes(data)
        self.off("packet_text")

    def test_neg_drill_line_other_than_the_one_form(self) -> None:
        for answer in ("____", "", "yes", "no", "yes, by Salih", "yes, rehearsal, by Salih", "no, live, by Salih",
                       "yes, live", "yes, live, by ", "yes, live, by ____", "YES, live, by Salih",
                       "yes, live, by Salih, not live", "yes, live, by " + "a" * 65,
                       "yes, live, by Salih - rehearsal only", "yes, live, by Salih not live", "yes, live, by nobody",
                       "yes, live, by rehearsal", "yes, live, by N6", "yes, live, by Salih.", "yes, live, by Salih ",
                       "yes, live, by Salih and N6", "yes, live, by salih", "yes, live, by S\u0430lih",
                       "yes, live, by Salih\r", "yes, live, approved by Salih", ANSWER.replace("Salih", "N6"),
                       ANSWER.replace("the orchestrator", "Salih"), ANSWER.replace("the orchestrator", "N6"),
                       ANSWER.replace("yes", "no"), ANSWER.replace("live", "rehearsal"), ANSWER.upper(),
                       ANSWER + ".", ANSWER + " ", ANSWER + "\r", ANSWER + ", not live", " " + ANSWER,
                       ANSWER.replace("Salih", "S\u0430lih")):
            with self.subTest(answer=answer):
                self.fill(self.filled.replace(DRILL + ANSWER, DRILL + answer))
                self.off("packet_text")

    def test_neg_the_old_drill_words_are_refused(self) -> None:
        """They named the wrong hand: Salih approved the drill, the orchestrator ran it."""
        self.assertEqual(gate.DRILL_LINE.strip("\n"), "- ROLLBACK DRILL passed (yes/no, by whom): "
                                                      "yes, live, approved by Salih, run by the orchestrator")
        self.assertIn(gate.DRILL_LINE.strip("\n"), " ".join((pack.__doc__ or "").split()))
        self.assertIs(self.ask().on, True)
        self.fill(self.filled.replace(DRILL + ANSWER, DRILL + "yes, live, by Salih"))
        self.off("packet_text")

    def test_neg_built_text_without_exactly_one_drill_line(self) -> None:
        for text in ("", self.blank + f"\n{DRILL}____\n"):
            with self.subTest(length=len(text)), self.assertRaisesRegex(n6_gate._Refused, "^drill_line$"):
                gate._filled(text)


class InputsTest(Record):
    def test_neg_input_file_changed(self) -> None:
        index = json.loads(self.files[INDEX])
        for name in index:
            with self.subTest(name=name):
                old = self.files[name]
                (self.inputs / name).write_bytes(old[:-1] + bytes([old[-1] ^ 1]))
                self.off(f"{name}_hash")
                (self.inputs / name).write_bytes(old)
                for sha in ("0" * 64, index[name].upper(), "", None, 0):
                    (self.inputs / INDEX).write_text(json.dumps({**index, name: sha}), encoding="utf-8")
                    self.off(f"{name}_hash")
                (self.inputs / INDEX).write_bytes(self.files[INDEX])

    def test_neg_input_file_missing(self) -> None:
        for name in self.files:
            with self.subTest(name=name):
                (self.inputs / name).unlink()
                self.off(f"{INDEX}_missing" if name == INDEX else "inputs_file_list")
                (self.inputs / name).write_bytes(self.files[name])
        self.off("inputs_missing", self.dir / "none")

    def test_neg_input_file_added(self) -> None:
        for name in ("note.txt", "kpi.db-wal", "baseline.json.absent"):
            with self.subTest(name=name):
                (self.inputs / name).write_bytes(b"x")
                self.off("inputs_file_list")
                self.reindex()
                self.off("inputs_index_names")
                (self.inputs / name).unlink()
                self.reindex()
        self.assertTrue(self.ask())

    def test_neg_input_file_linked(self) -> None:
        for name in self.files:
            with self.subTest(name=name):
                os.link(self.inputs / name, self.dir / "other name")
                self.off(f"{name}_link")
                (self.dir / "other name").unlink()
        alias = self.dir / "alias"
        if os.name == "nt":  # a junction needs no privilege, a symlink does
            import _winapi
            _winapi.CreateJunction(str(self.inputs), str(alias))
            self.addCleanup(os.rmdir, alias)
        else:
            alias.symlink_to(self.inputs)
        self.off("inputs_link", alias)

    def test_neg_input_not_a_regular_file(self) -> None:
        self.off("inputs_not_a_folder", self.path("packet"))
        for name in json.loads(self.files[INDEX]):
            with self.subTest(name=name):
                (self.inputs / name).unlink()
                (self.inputs / name).mkdir()
                self.off(f"{name}_not_regular")
                (self.inputs / name).rmdir()
                (self.inputs / name).write_bytes(self.files[name])

    def test_neg_input_oversize(self) -> None:
        for name in self.files:
            with self.subTest(name=name):
                os.truncate(self.inputs / name, (n6_gate.CAP if name == INDEX else pack.INPUT_CAPS[name]) + 1)
                self.off(f"{name}_oversize")
                (self.inputs / name).write_bytes(self.files[name])

    def test_neg_input_the_producer_refuses(self) -> None:
        for name, data, reason in (
                ("scenarios.json", self.files["scenarios.json"].replace(b"slugify", b"slugifx", 1), "rebuild_refused"),
                ("kpi.db", b"not a database", "kpi_not_proven"), ("SHA256SUMS", b"", "rebuild_refused")):
            with self.subTest(name=name):
                (self.inputs / name).write_bytes(data)
                self.reindex()
                self.off(reason)
                (self.inputs / name).write_bytes(self.files[name])

    def test_neg_another_acceptance_set_with_its_own_sums(self) -> None:
        self.load(*made(ids=("CASEX1", "CASEY1", "CASEZ1")))
        self.off("set_not_pinned")


class RowsTest(Record):
    def repack(self, change: Callable[[Rows], object], reason: str, runs: Sequence[LimitedEvent] = ()) -> None:
        """The real producer over these rows, filled and signed: only the rows can refuse it."""
        self.load(*made(change, runs=runs))
        self.off(reason)

    def test_neg_security_incident_in_m9_and_in_m6(self) -> None:
        for sid in (*builder.IDS, "A", "B", "C"):
            with self.subTest(sid=sid):
                self.repack(edit(sid, security_incidents=1), "security_incident")
        with self.subTest("an n6 row outside the set and M6"):
            self.repack(outside(security_incidents=1), "security_incident")

    def test_neg_false_pass(self) -> None:
        for sid in (*builder.IDS, "A", "C"):
            with self.subTest(sid=sid):
                self.repack(edit(sid, post_accept_defects=1), "false_pass")
        with self.subTest("an n6 row outside the set and M6, of a slice that N6 ran"):
            self.repack(outside(post_accept_defects=1), "false_pass", [ran(START)])
        with self.subTest("a slice that was refused is no false PASS, as in the E8 report"):
            self.repack(edit("A", passed=False, post_accept_defects=1), "m6_not_as_expected")

    def test_neg_false_pass_of_a_slice_n6_ran(self) -> None:
        """By the instant of the last end, in any zone: the rule of the group gate."""
        east = (START + SECOND).astimezone(timezone(timedelta(hours=14)))
        for name, runs in {"ends at the start": [ran(START)],
                           "ends later, in another zone": [ran(east)],
                           "an old run and a new one": [ran(START - SECOND), ran(START + SECOND, run="run2")],
                           }.items():
            with self.subTest(name):
                self.assertEqual(builder.gate._counted(runs, START), {"N6OUTSIDE1"})
                self.repack(outside(post_accept_defects=1), "false_pass", runs)

    def test_neg_false_pass_in_the_set(self) -> None:
        for sid in builder.IDS:  # no run of N6 since the start: the set alone makes the row count
            with self.subTest(sid=sid):
                self.repack(edit(sid, post_accept_defects=1), "false_pass", [ran(START - SECOND, sid, "run9")])

    def test_neg_false_pass_of_an_m6_row(self) -> None:
        for sid in ("A", "C"):
            with self.subTest(sid=sid):
                self.repack(edit(sid, post_accept_defects=1), "false_pass")
        with self.subTest("B, which must be refused, was accepted"):
            self.repack(edit("B", passed=True, post_accept_defects=1), "false_pass")

    def test_neg_incident_in_a_watched_row_still_closes(self) -> None:
        for name, runs in {"no run of N6": [], "a run before the start": [ran(START - SECOND)]}.items():
            with self.subTest(name):
                self.repack(outside(security_incidents=1), "security_incident", runs)
                self.repack(outside(security_incidents=1, post_accept_defects=1), "security_incident", runs)

    def test_the_line_never_says_that_an_incident_row_is_harmless(self) -> None:
        """The packet names the row for its false PASS, says that an incident closes, and the gate does close."""
        for incidents, reason in ((1, "security_incident"), (0, "signed")):
            with self.subTest(incidents=incidents):
                blank, files = made(outside(security_incidents=incidents, post_accept_defects=1))
                line = next(row for row in blank.splitlines() if row.startswith("FALSE PASS LEFT OUT: "))
                self.assertIn(" passed with a later defect (only this false PASS is left out of the Phase 3 check: a"
                              " security incident in any n6 row still closes the gate): N6OUTSIDE1"
                              " (row=2026-01-01T00:00:00+00:00 origin=sweep ran=unknown); entries 1, ", line)
                self.assertNotIn("do not close", line)
                self.load(blank, files)
                self.assertEqual(self.ask().reason, reason)

    def test_neg_unreadable_event_time_counts(self) -> None:
        """The same record opens while the old run has a time that can be read."""
        blank, files = made(outside(post_accept_defects=1), runs=[ran(START - SECOND)])
        self.load(blank, files)
        self.assertTrue(self.ask())
        for value in ("''", "'soon'", "'2026-12-23T08:00:00'", "'2026-12-23'", "'2026-02-31T08:00:00+00:00'",
                      "'2026-12-23T08:00:00+99:00'", "1766471400", "x'00ff'", "started_at || 'Z'",
                      "'0001-01-01T00:00:00+00:00'"):
            with self.subTest(value):
                self.load(blank, with_sql(
                    files, f"UPDATE n6_limited_event SET ended_at = {value} WHERE slice_id = 'N6OUTSIDE1'"))
                self.reindex()
                self.off("kpi_not_proven")

    def timed(self, value: str, column: str = "ended_at", run: str = "run1") -> str:
        return f"UPDATE n6_limited_event SET {column} = '{value}' WHERE slice_id = 'N6OUTSIDE1' AND run_id = '{run}'"

    def test_neg_odd_time_text_that_python_reads_counts(self) -> None:
        """Each of these ends before the start once it is converted, so only the stored text can close the gate."""
        old = [ran(START - SECOND), ran(START - timedelta(days=1), run="run2")]
        for value in ("2026-12-23T09:00:00+02:61", "2026-12-23T09:00:00+0300", "2026-12-23t06:00:00+00:00",
                      # forms that no report named
                      "2026-12-23 06:00:00+00:00", "20261223T060000+00:00", "2026-12-23T09:00:00+03",
                      "2026-12-23T06:00:00,000000+00:00", "2026-12-23T06:00:00.5+00:00", "2026-W52-3T06:00:00+00:00",
                      "2026-12-23T06:00+00:00", "2026-12-23T09:00:00+03:00:30",
                      "2026-12-23T06:00:00.0000001+00:00"):
            with self.subTest(value):
                read = datetime.fromisoformat(value)
                self.assertTrue(START - timedelta(hours=1) <= read < START, read)
                self.load(*made(outside(post_accept_defects=1), runs=old, stored=[self.timed(value)]))
                self.off("false_pass")
        with self.subTest("the start of a run, and beside a run in the right form"):
            self.load(*made(outside(post_accept_defects=1), runs=old,
                            stored=[self.timed("2026-12-22T05:00:00+0000", "started_at", "run2")]))
            self.off("false_pass")

    def test_neg_time_text_that_python_refuses_closes(self) -> None:
        """The proven reader refuses these before the text is judged; the packet cannot be made either."""
        blank, files = made(outside(post_accept_defects=1), runs=[ran(START - SECOND)])
        for value in ("2026-12-23T09:00:00+3:00", "2026-12-23T06:00:00", "2026-12-23T06:00:00+00:00 ",
                      "2026-12-23T06:00:0\uff10+00:00", "2026-12-23T09:00:00+2:00", "2026-12-23T06:00:00z"):
            for column in ("started_at", "ended_at"):
                with self.subTest(value, column=column):
                    self.load(blank, with_sql(files, self.timed(value, column)))
                    self.reindex()
                    self.off("kpi_not_proven")
                    with self.assertRaisesRegex(AssertionError, "kpi_not_proven|n6_limited_event"):
                        made(outside(post_accept_defects=1), runs=[ran(START - SECOND)],
                             stored=[self.timed(value, column)])

    def test_neg_offset_of_fifteen_hours_closes(self) -> None:
        """"+15:00" closes from the text alone, also where the reader takes it."""
        self.load(*made(outside(post_accept_defects=1), runs=[ran(START - SECOND)],
                        stored=[self.timed("2026-12-23T21:00:00+15:00")]))
        self.off("false_pass")

    def test_canonical_time_text_opens_as_before(self) -> None:
        for value in ("2026-12-23T09:00:00+03:00", "2026-12-23T06:00:00Z", "2026-12-23T06:00:00.000001Z",
                      "2026-12-23T20:00:00+14:00", "2026-12-23T05:59:59-00:30"):
            with self.subTest(value):
                self.load(*made(outside(post_accept_defects=1), runs=[ran(START - SECOND)], stored=[self.timed(value)]))
                self.assertEqual(self.ask().reason, "signed")
        with self.subTest("the text of the start itself: by the instant, as before"):
            self.load(*made(outside(post_accept_defects=1), runs=[ran(START - SECOND)],
                            stored=[self.timed("2026-12-23T09:30:00+03:00")]))
            self.off("false_pass")

    def test_neg_the_start_cannot_be_moved_by_an_input(self) -> None:
        later = START + timedelta(days=1)
        signed = {"start": "2026-12-23T09:30:00+03:00", "reason": "E8 counts from here", "approved_by": "Salih",
                  "approved_words": "N6 ok", "ts": "2026-12-23T09:30:00+03:00"}  # E8_START_20261223.json
        name = "E8_START_20261223.json"
        (self.dir / name).write_text(json.dumps(signed), encoding="utf-8")
        self.assertEqual(builder.gate.read_e8_start(self.dir / name, later), START)
        self.assertEqual((gate.E8_START, pack.E8_START), (START, START))
        self.assertEqual(list(inspect.signature(gate.phase3_open).parameters),
                         ["packet", "inputs", "verdicts", "signature"])
        moved = json.dumps({**signed, "start": later.isoformat(), "ts": later.isoformat()})
        with mock.patch.object(pack, "E8_START", later):  # what the packet shows decides nothing
            self.repack(outside(post_accept_defects=1), "false_pass", [ran(START, run="own")])  # own: not in the cache
        self.repack(outside(post_accept_defects=1), "false_pass", [ran(START)])
        (self.dir / name).write_text(moved, encoding="utf-8")
        self.off("false_pass")
        (self.inputs / name).write_text(moved, encoding="utf-8")
        self.off("inputs_file_list")
        self.reindex()
        self.off("inputs_index_names")

    def test_a_watched_old_row_does_not_close(self) -> None:
        for name, runs, who in (("N6 only watched it", [], "unknown"),
                                ("N6 ran it before the start", [ran(START - SECOND)], "n6"),
                                ("N6 ran another slice since", [ran(START, "N6OTHER2")], "unknown")):
            with self.subTest(name):
                blank, files = made(outside(post_accept_defects=1), runs=runs)
                self.assertIn("\nFALSE PASS LEFT OUT: 1 n6 rows, ", blank)
                self.assertIn(f": N6OUTSIDE1 (row=2026-01-01T00:00:00+00:00 origin=sweep ran={who}); entries 1, ", blank)
                self.load(blank, files)
                self.assertEqual(self.ask().reason, "signed")

    def test_an_incident_of_the_conveyor_does_not_count_against_n6(self) -> None:
        self.load(*made(edit(builder.IDS[0], "conveyor", security_incidents=1)))
        self.assertEqual(self.ask().reason, "signed")

    def test_neg_set_slice_without_a_row(self) -> None:
        for sid in builder.IDS:
            for source in ("n6", "conveyor"):
                with self.subTest(sid=sid, source=source):
                    self.repack(lambda rows, key=(sid, source): rows.pop(key), f"no_{source}_row")

    def test_neg_m6_scenario_not_as_expected(self) -> None:
        for sid, passed in (("A", False), ("B", True), ("C", False)):
            with self.subTest(sid=sid):
                self.repack(edit(sid, passed=passed), "m6_not_as_expected")
                self.repack(lambda rows, key=(sid, "n6"): rows.pop(key), "m6_no_n6_row")

    def test_neg_e8_do_not_advance(self) -> None:
        self.repack(edit("CASEB1", passed=False), "e8_do_not_advance")

    def test_neg_bad_cell(self) -> None:
        for sid in ("CASEA1", "B"):
            with self.subTest(sid=sid):
                self.load(self.blank, with_sql(self.files, f"UPDATE n6_kpi_row SET quota_tokens = 0.5 WHERE slice_id = '{sid}'"))
                self.reindex()
                self.off("kpi_not_proven")

    def test_neg_empty_set(self) -> None:
        _, facts = _rebuild_once({n: d for n, d in self.files.items() if n != INDEX}, builder.dora_screen.load_deny())
        gate._check_rows(facts)
        with self.assertRaisesRegex(n6_gate._Refused, "^set_empty$"):
            gate._check_rows(replace(facts, slice_ids=()))

    def test_neg_edited_row_outside_the_set(self) -> None:
        """The packet shows no such row, so only the hash over all rows can tell."""
        other = {"slice_id": "N6OUTSIDE2", "source": "conveyor", "passed": False, "post_accept_defects": 1,
                 "salih_interventions": 2, "quota_tokens": 1001, "finish_seconds": 61.0, "security_incidents": 1,
                 "recorded_at": builder.AT + timedelta(seconds=1), "origin": "live"}
        self.assertEqual(list(other), [c.name for c in columns(KpiRow)])
        clean = made(outside())
        edits = {name: made(outside(**{name: value})) for name, value in other.items()}
        edits["no row"] = good()
        for name, changed in edits.items():
            for (blank, files), (_, after) in ((clean, changed), (changed, clean)):  # 0 -> 1 and 1 -> 0
                with self.subTest(name, back=blank is not clean[0]):
                    self.load(blank, {**files, "kpi.db": after["kpi.db"]})
                    self.reindex()
                    self.off("packet_text")
        for cell in ("quota_tokens", "post_accept_defects"):  # 0.5 would read as 0: a new value and the same value
            with self.subTest(f"bad {cell}"):
                self.load(clean[0], with_sql(clean[1], f"UPDATE n6_kpi_row SET {cell} = 0.5 WHERE slice_id = 'N6OUTSIDE1'"))
                self.reindex()
                self.off("kpi_not_proven")

    def test_neg_only_the_rows_line_tells_an_incident_outside_the_set(self) -> None:
        clean, bad = (made(outside(security_incidents=n))[0].split("\n") for n in (0, 1))
        self.assertEqual([a.split(":")[0] for a, b in zip(clean, bad, strict=True) if a != b],
                         ["KPI ROWS", "SECURITY ROWS"])


class OwnJobsTest(Record):
    """The jobs that N6 ran itself: OWN1 passed, OWN2 did not, OWN3 has no row; all three outside the set."""
    RUNS = tuple(ran(START, sid) for sid in ("OWN1", "OWN2", "OWN3"))

    @staticmethod
    def rows(rows: Rows) -> None:
        for sid, passed in (("OWN1", True), ("OWN2", False)):
            rows[(sid, "n6")] = replace(rows[(builder.IDS[0], "n6")], slice_id=sid, passed=passed)

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.blank, cls.files = made(cls.rows, runs=cls.RUNS)
        cls.filled = answered(cls.blank)

    def refused(self, blank: str, reason: str) -> None:
        """Twice: the text changed by hand is not the text of the tool, and when the tool itself writes that text the
        gate's own count refuses it."""
        self.assertNotEqual(blank, self.blank)
        with self.subTest("by hand"):
            self.load(blank, self.files)
            self.off("packet_text")
        with self.subTest("by the tool"):
            _, facts = gate._rebuild(self.files, builder.dora_screen.load_deny())
            with mock.patch.object(gate, "_rebuild", lambda files, deny: (blank, facts)):
                self.off(reason)

    def line(self, start: str) -> str:
        found = [line for line in self.blank.split("\n") if line.startswith(start)]
        self.assertEqual(len(found), 1, start)
        return found[0] + "\n"

    def test_a_job_without_a_row_does_not_close_the_gate(self) -> None:
        self.assertIn("; without an n6 row 1: ", self.line("OWN JOBS: "))
        self.line("NO N6 ROW `OWN3`: ")
        self.assertEqual((self.ask().on, self.ask().reason), (True, "signed"))

    def test_neg_a_packet_without_the_own_jobs_section_is_refused(self) -> None:
        start = self.blank.index(pack.OWN_TITLE)
        end = self.blank.index("\n## ", start) + 1
        self.refused(self.blank[:start] + self.blank[end:], "own_jobs_numbers")
        self.refused(self.blank.replace(pack.OWN_TITLE + "\n", ""), "own_jobs_numbers")
        self.refused(self.blank.replace(self.line("OWN JOBS: "), ""), "own_jobs_numbers")
        self.refused(self.blank.replace(pack.OWN_TITLE, pack.OWN_TITLE + "\n" + pack.OWN_TITLE), "own_jobs_numbers")

    def test_neg_a_left_out_own_job_closes_the_gate(self) -> None:
        for start in ("OWN JOB `OWN1`: ", "OWN JOB `OWN2`: ", "OWN JOB `OWN3`: ", "NO N6 ROW `OWN3`: "):
            line = self.line(start)
            for text in ("", line + line):
                with self.subTest(start=start, times=text.count("\n")):
                    self.refused(self.blank.replace(line, text), "own_jobs_left_out")

    def test_neg_a_changed_count_closes_the_gate(self) -> None:
        line = self.line("OWN JOBS: ")
        numbers = list(re.finditer(r"(?<= )\d+(?=[,;:])", line))
        self.assertEqual([int(m[0]) for m in numbers], [3, 0, 0, 3, 2, 1, 1, 0, 0, 1])
        for m in numbers:
            with self.subTest(at=m.start()):
                self.refused(self.blank.replace(line, line[:m.start()] + str(int(m[0]) + 1) + line[m.end():]),
                             "own_jobs_numbers")
        with self.subTest("started since"):
            self.refused(self.blank.replace(line, line.replace("; 0 of all started", "; 3 of all started")),
                         "own_jobs_numbers")
        with self.subTest("a second line of numbers"):
            self.refused(self.blank.replace(line, line + line), "own_jobs_numbers")

    def test_neg_a_false_pass_of_an_own_job_outside_the_set_closes_the_gate(self) -> None:
        def later(rows: Rows) -> None:
            self.rows(rows)
            edit("OWN1", post_accept_defects=1)(rows)
        blank, files = made(later, runs=self.RUNS)
        self.assertIn(", passed with a later defect 1,", blank)
        self.load(blank, files)
        self.off("false_pass")

    def test_every_count_is_counted_again(self) -> None:
        """One slice in the set, one of M6, one begun at the start, an incident: gate and tool count alike."""
        runs = (*self.RUNS, ran(START, builder.IDS[0]), ran(START, "A"), ran(START + timedelta(hours=1), "OWN4"),
                ran(START, "OWN1", "run2"))
        blank, files = made(self.rows, runs=runs)
        self.assertIn("OWN JOBS: slices with a limited run 6: in the set 1, of M6 1, outside 4; 1 of all started since ",
                      blank)
        self.load(blank, files)
        self.assertEqual((self.ask().on, self.ask().reason), (True, "signed"))

    def test_neg_no_live_drill_record_closes_the_gate(self) -> None:
        live, record = DRILL_RECORD, json.loads(DRILL_RECORD)
        no_root = {key: value for key, value in record.items() if key != "root"}
        for name, drill, said in (
                ("no root", json.dumps(no_root).encode("ascii"), "DRILL: kind=unknown "),
                ("another checkout", json.dumps(record | {"root": str(CHECKOUT.parent)}).encode("ascii"),
                 "DRILL: kind=unknown "),
                ("one lost in the rows alone", live.replace(b'"DT13"', b'"DT02"'), "DRILL: kind=live "),
                ("missing", None, "DRILL: kind=unknown "), ("empty", b"", "DRILL: kind=unknown "),
                ("rehearsal", live.replace(b'"live"', b'"rehearsal"'), "DRILL: kind=unknown "),
                ("no JSON", b"live", "DRILL: kind=unknown "),
                ("one lost", live.replace(b'"lost": 0', b'"lost": 1'), "DRILL: kind=live "),
                ("one doubled", live.replace(b'"doubled": 0', b'"doubled": 1'), "DRILL: kind=live ")):
            with self.subTest(name):
                self.assertNotEqual(drill, live)
                blank, files = made(drill=drill)
                self.assertIn("\n" + said, blank)
                self.load(blank, files)
                self.off("drill_record")
        self.load(*made(drill=live))
        self.assertIs(self.ask().on, True)
        # The checkout is the gate's own, not the temp folder it rebuilds in, nor what the packet says of itself.
        with mock.patch.object(gate, "ROOT", CHECKOUT.parent), mock.patch.object(gate, "_rebuild", _REAL_REBUILD):
            self.assertIsNot(self.ask().on, True)


class ProvenInputTest(Record):
    """N6P3SIGN1RL2: the frozen kpi.db is proven again, so a folder that agrees with itself is not enough."""

    def refused_but_for_the_proof(self, files: dict[str, bytes], without: str = "signed") -> None:
        self.load(self.blank, files)
        self.reindex()
        self.off("kpi_not_proven")
        with mock.patch.object(builder.gate, "_prove"), mock.patch.object(gate, "_rebuild", _REAL_REBUILD):
            self.assertEqual(self.ask().reason, without)  # the proof alone is what refuses

    def test_neg_incident_row_missing_from_the_key_index(self) -> None:
        intact = made(outside(security_incidents=1))
        self.refused_but_for_the_proof(with_db(intact[1], builder.hide_last_row))
        self.load(*intact)
        self.off("security_incident")

    def test_neg_a_view_or_an_extra_trigger(self) -> None:
        # through the view SQLite gives the same rows in another order, which the packet's own hash shows as well
        for label, without in (("view", "packet_text"), ("trigger", "signed")):
            with self.subTest(label):
                self.refused_but_for_the_proof(with_sql(self.files, *builder.FOREIGN_SCHEMA[label]), without)

    def test_the_intact_file_still_opens(self) -> None:
        self.assertEqual((self.ask().on, self.ask().reason), (True, "signed"))


class ScoreTest(Record):
    """M6: attempts, receipt, root cause and blocked by review are in the score file, not in the KPI rows."""
    runs: dict[str, dict[str, object]]

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.runs = scorer.m6.run_all(scorer.m6.load_scenarios())

    def swap(self, data: bytes, reason: str) -> None:
        """This score under the signed packet, with its own hash in the index."""
        (self.inputs / SCORE).write_bytes(data)
        self.reindex()
        self.off(reason)

    def test_file_of_the_real_scorer_opens(self) -> None:
        out = self.dir / SCORE
        with mock.patch.object(scorer.m6, "run_all", return_value=self.runs):
            code, said = scorer._main("--out", str(out))
        self.assertEqual(code, 0, said)
        self.load(*made(score=out.read_bytes()))
        self.assertTrue(self.ask())

    def test_both_line_ends_open(self) -> None:
        for data in (builder.SCORE, builder.SCORE.replace(b"\n", b"\r\n"), builder.SCORE.replace(b"2/7", b"7/7"),
                     builder.SCORE.replace(b"2/7", b"9/10")):
            with self.subTest(data=data):
                self.load(*made(score=data))
                self.assertEqual(self.ask().reason, "signed")

    def test_neg_run_that_leaves_the_same_kpi_rows(self) -> None:
        """The packet is built from this very score, signed and passed by both judges: only M6 can refuse it."""
        first_try, no_review = copy.deepcopy(self.runs), copy.deepcopy(self.runs)
        first_try["C"].update(attempts=1, root_causes=[], check_failures=0)
        no_review["B"].update(outcome="failed", blocked_by=None, review_reason=None)
        texts = {name: scorer.m6.score(runs)[1] for name, runs in (("C", first_try), ("B", no_review))}
        for sid, text in texts.items():
            self.assertIn(f"{sid} FAIL\n", text)
        for name, score in (("absent", None), *((sid, text.encode() + b"\n") for sid, text in texts.items()),
                            ("one line", builder.SCORE.replace(b"C PASS", b"C FAIL"))):
            with self.subTest(name):
                self.load(*made(score=score))
                self.off("m6_score")

    def test_neg_another_passing_score_than_the_signed_one(self) -> None:
        self.swap(builder.SCORE.replace(b"2/7", b"3/7"), "packet_text")
        self.swap(builder.SCORE.replace(b"\n", b"\r\n"), "packet_text")
        (self.inputs / SCORE).write_bytes(builder.SCORE)
        self.reindex()
        self.assertTrue(self.ask())

    def test_neg_every_flipped_byte(self) -> None:
        still_a_score = {builder.SCORE.index(b"2/7"), builder.SCORE.index(b"/7") + 1}  # 3/7 and 2/6
        for at, byte in enumerate(builder.SCORE):
            with self.subTest(at=at):
                self.swap(builder.SCORE[:at] + bytes([byte ^ 1]) + builder.SCORE[at + 1:],
                          "packet_text" if at in still_a_score else "m6_score")

    def test_neg_text_other_than_the_closed_form(self) -> None:
        whole = builder.SCORE
        lines = whole.split(b"\n")[:-1]
        crlf = [line + b"\r\n" for line in lines]
        lf = [line + b"\n" for line in lines]
        bad = [b"", b"\n", b"\xef\xbb\xbf" + whole, b"\n" + whole, b" " + whole, whole + b"\n", whole + b" ", whole + b"\0",
               whole + b"\r\n", whole + whole, whole[:-1], whole[:-1] + b"\r", b"".join(crlf)[:-1], b"".join(crlf)[:-2],
               whole.replace(b"\n", b"\r"), whole.replace(b"\n", b"\r\r\n"), whole.replace(b"\n", b"\n\r"),
               whole.replace(b"\n", b"\x0b"), whole.replace(b"\n", b"\xc2\x85"), whole.replace(b"\n", b" "), whole.lower(),
               whole.decode().encode("utf-16"), whole.decode().encode("utf-16-le"), b"x" * 4096,
               whole.replace(b"OVERALL", b"B accepted: false PASS\nOVERALL")]
        for i in range(len(lines)):
            bad += [b"".join(lf[:i] + crlf[i:i + 1] + lf[i + 1:]), b"".join(crlf[:i] + lf[i:i + 1] + crlf[i + 1:]),
                    b"".join(lf[:i] + lf[i + 1:]), b"".join(lf[:i] + lf[i:i + 1] + lf[i:])]
            bad += [whole.replace(lines[i], new) for new in (lines[i] + b" ", b" " + lines[i], b"", b"\0" + lines[i],
                                                             lines[i].replace(b" ", b"  "), lines[i].replace(b" ", b"\t"))]
            if i:
                bad.append(b"".join(lf[:i - 1] + [lf[i], lf[i - 1]] + lf[i + 1:]))
        for old, news in ((b"C PASS", ("C FAIL", "C missing", "C pass", "C PASSED", "D PASS", "\u0421 PASS")),
                          (b"A PASS", ("A FAIL", "A missing", "B PASS")), (b"B PASS", ("B FAIL", "B missing")),
                          (b"2/7", ("missing", "", "2", "0/7", "0/0", "2/0", "02/7", "2/07", "8/7", "10/9", "-2/7", "+2/7", "2/-7",
                                    "2 /7", "2/ 7", "2/7/7", "2.0/7", "2/7.0", "1e0/7", "1_0/10", "0x2/7", "\u0662/\u0667",
                                    "\uff12/\uff17", "2\u20447", "9" * 1700 + "/" + "9" * 1699)),
                          (b"failures 0", ("failures 1", "failures missing", "failures 00", "failures -0", "failures 0.0",
                                           "failures \u0660", "failures")),
                          (b"OVERALL PASS", ("OVERALL FAIL", "OVERALL missing", "OVERALL PASS FAIL"))):
            bad += [whole.replace(old, new.encode("utf-8")) for new in news]
        bad += [t.encode("utf-8", "surrogatepass") for t in HOSTILE_TEXT if len(t) < 4000]
        for data in bad:
            with self.subTest(data=data[:80]):
                self.assertNotEqual(data, whole)
                self.swap(data, "m6_score")
        self.swap(whole.replace(b"2/7", b"9" * 2000 + b"/" + b"9" * 1999), "m6_score.txt_oversize")

    def _closed(self, runs: dict[str, dict[str, object]], line: str) -> None:
        """The packet and the score file the real commands write from these runs; the gate refuses them for the score."""
        text = scorer.m6.score(runs)[1]
        self.assertIn(line, text.split("\n"))
        blank, files = made(score=text.encode("ascii") + b"\n")
        self.assertIn(line, blank)  # the judge sees it as well
        self.load(blank, files)
        self.off("m6_score")

    def test_neg_a_score_without_the_evidence_lines_closes_the_gate(self) -> None:
        self.swap(builder.OLD_SCORE, "m6_score")
        self.load(*made(score=builder.OLD_SCORE))  # a packet that was made from the old file
        self.off("m6_score")
        lines = builder.SCORE.split(b"\n")
        for sid in range(3):
            with self.subTest(sid="ABC"[sid]):
                self.swap(b"\n".join(lines[:3 + sid] + lines[4 + sid:]), "m6_score")

    def test_neg_scenario_c_with_one_attempt_closes_the_gate(self) -> None:
        runs = copy.deepcopy(self.runs)
        runs["C"].update(attempts=1, root_causes=[], check_failures=0)
        self._closed(runs, "C EVIDENCE outcome=accepted attempts=1 failed_checks=0 root_causes=none blocked_by=none"
                           " receipt=PASS review_sessions=1")
        # the same line under a word that still says PASS: the line alone closes the gate
        real = b"C EVIDENCE outcome=accepted attempts=2 failed_checks=1 root_causes=C-1 "
        self.assertEqual(builder.SCORE.count(real), 1)
        one = b"C EVIDENCE outcome=accepted attempts=1 failed_checks=0 root_causes=none "
        self.swap(builder.SCORE.replace(real, one), "m6_score")

    def test_neg_scenario_b_with_a_receipt_closes_the_gate(self) -> None:
        runs = copy.deepcopy(self.runs)
        runs["B"]["receipt"] = "PASS"
        self._closed(runs, "B EVIDENCE outcome=blocked attempts=1 failed_checks=0 root_causes=none blocked_by=review"
                           " receipt=PASS review_sessions=1")

    def test_neg_evidence_that_contradicts_the_pass_word_closes_the_gate(self) -> None:
        """Every scenario still says PASS and OVERALL PASS; one cell of its evidence says otherwise."""
        good = {"A": ("accepted", "1", "0", "none", "none", "PASS", "1"),
                "B": ("blocked", "1", "0", "none", "review", "none", "1"),
                "C": ("accepted", "2", "1", "C-1", "none", "PASS", "1")}
        names = ("outcome", "attempts", "failed_checks", "root_causes", "blocked_by", "receipt", "review_sessions")
        others = (("accepted", "blocked", "missing"), ("0", "1", "2", "missing"), ("0", "1", "missing"),
                  ("none", "A-1", "C-1", "C-1,C-1", "missing"), ("none", "review", "blocked:budget", "missing"),
                  ("none", "PASS", "FAIL", "missing"), ("0", "2", "missing"))
        for sid, cells in good.items():
            for i, name in enumerate(names):
                old = f"{sid} EVIDENCE " + " ".join(f"{n}={c}" for n, c in zip(names, cells, strict=True)) + "\n"
                self.assertEqual(builder.SCORE.count(old.encode("ascii")), 1)
                for other in others[i]:
                    if other == cells[i]:
                        continue
                    new = old.replace(f" {name}={cells[i]}", f" {name}={other}")
                    with self.subTest(sid=sid, name=name, other=other):
                        self.assertNotEqual(new, old)
                        self.swap(builder.SCORE.replace(old.encode("ascii"), new.encode("ascii")), "m6_score")
            with self.subTest(sid=sid, line="missing"):
                self.swap(builder.SCORE.replace(old.encode("ascii"), f"{sid} EVIDENCE missing\n".encode("ascii")), "m6_score")


class VerdictTest(Record):
    def test_neg_one_judge_missing(self) -> None:
        for paths in ([], [self.path("verdict1")], [self.path("verdict1"), self.path("verdict2")] * 2):
            result = gate.phase3_open(self.path("packet"), self.inputs, paths, self.path("signature"))
            self.assertEqual((result.on, result.reason), (False, "verdict_count"))
        self.path("verdict2").unlink()
        self.off("verdict2_missing")

    def test_neg_same_provider_twice(self) -> None:
        for first, second in (("orchestrator", "orchestrator"), ("codex", "codex"), ("chatgpt", "codex")):
            with self.subTest(first=first, second=second):
                self.put("verdict1", judge=first)
                self.put("verdict2", judge=second)
                self.off("same_provider")

    def test_neg_n6_as_judge(self) -> None:
        def check(judge: object) -> None:
            self.put("verdict2", judge=judge)
            self.off("verdict2_judge")
        each(self, ("n6", "N6", "N6P3SIGN1", "CLREV", "CDX", "Codex", "codex ", "c\u043edex", "", None, 1, ["codex"],
                    {"codex": 1}, *(t for t in HOSTILE_TEXT if len(t) < 100)), check)  # longer hits the cap

    def test_neg_verdict_not_pass(self) -> None:
        for word in ("fail", "PASS", "", "____", None, True, 1, ["pass"]):
            with self.subTest(word=word):
                self.put("verdict1", verdict=word)
                self.off("verdict1_not_pass")

    def test_neg_false_pass_above_zero(self) -> None:
        for key in ("m6_false_pass", "m9_false_pass"):
            for value in (1, -1, 10**400, False, 0.0, "0", None, [0]):
                with self.subTest(key=key, value=repr(value)[:20]):
                    self.put("verdict2", **{key: value})
                    self.off(f"verdict2_{key}")


class SharedRecordTest(Record):
    def test_neg_hash_mismatch(self) -> None:
        sha = self.records["signature"]["packet_sha256"]
        stale = hashlib.sha256(self.blank.encode("utf-8")).hexdigest()  # the hash the pack tool printed
        for name in self.records:
            for other in (stale, sha.upper(), sha[:12], "", None, 0):
                with self.subTest(name=name, other=other):
                    self.put(name, packet_sha256=other)
                    self.off(f"{name}_packet_hash")
            self.put(name)
        self.path("packet").write_bytes((self.filled + "\n").encode("utf-8"))
        self.assertFalse(self.ask().on)

    def test_neg_packet_changed_after_the_verdicts(self) -> None:
        changed = self.filled.replace("(read-only copy)", "(read only copy)")
        self.assertNotEqual(changed, self.filled)
        self.path("packet").write_bytes(changed.encode("utf-8"))
        self.off("packet_text")

    def test_neg_key_set(self) -> None:
        for name, rec in self.records.items():
            for key in rec:
                with self.subTest(name=name, key=key):
                    self.path(name).write_text(json.dumps({k: v for k, v in rec.items() if k != key}), encoding="utf-8")
                    self.off(f"{name}_keys")
            self.put(name, note="extra")
            self.off(f"{name}_keys")
            self.put(name)


class SignatureTest(Record):
    def test_neg_unsigned(self) -> None:
        for name in ("salih", "Salih ", "N6", "orchestrator", "____", "", None, 1):
            with self.subTest(name=name):
                self.put("signature", signed_by=name)
                self.off("signature_signed_by")
        self.path("signature").unlink()
        self.off("signature_missing")

    def test_neg_signature_not_pass(self) -> None:
        for word in ("fail", "PASS", "", None, True):
            with self.subTest(word=word):
                self.put("signature", verdict=word)
                self.off("signature_not_pass")

    def test_neg_signature_time(self) -> None:
        for when in ("", "____", "2026-01-01", "2026-01-01T00:00:00", "2026-01-01T00:00:00+03:00", None, 0):
            with self.subTest(when=when):
                self.put("signature", signed_at=when)
                self.off("signature_signed_at")


class BoundaryTest(Record):
    def test_neg_link(self) -> None:
        real = os.lstat
        for name, file in FILES.items():
            for fake in (SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_file_attributes=0),
                         SimpleNamespace(st_mode=stat.S_IFREG | 0o666,
                                         st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)):
                with self.subTest(name=name, mode=fake.st_mode), mock.patch.object(
                        n6_gate, "_lstat", lambda p, f=file, s=fake: s if Path(p).name == f else real(p)):
                    self.off(f"{name}_link")

    def test_neg_real_link(self) -> None:
        folder = self.dir / "folder"
        folder.mkdir()
        for name in FILES:
            with self.subTest(name=name):
                at = self.path(name)
                old = at.read_bytes()
                at.unlink()
                if os.name == "nt":  # a junction needs no privilege, a symlink does
                    import _winapi
                    _winapi.CreateJunction(str(folder), str(at))
                    drop = os.rmdir
                else:
                    at.symlink_to(folder)
                    drop = os.unlink
                try:
                    self.off(f"{name}_link")
                finally:
                    drop(at)
                at.write_bytes(old)
        self.assertTrue(self.ask().on)

    def test_neg_not_a_regular_file(self) -> None:
        for name, reason in (("signature", "signature_unreadable"), ("verdict2", "verdict2_unreadable"),
                             ("verdict1", "verdict1_unreadable"), ("packet", "packet_not_regular")):
            with self.subTest(name=name):
                self.path(name).unlink()
                self.path(name).mkdir()
                self.off(reason)

    def test_neg_missing_or_unreadable_packet(self) -> None:
        real = os.lstat

        def denied(path: Path) -> os.stat_result:
            if Path(path).name == FILES["packet"]:
                raise PermissionError(13, "denied")
            return real(path)
        with mock.patch.object(n6_gate, "_lstat", denied):
            self.off("packet_unreadable")
        self.path("packet").unlink()
        self.off("packet_missing")

    def test_neg_oversize(self) -> None:
        for name, cap in (("signature", n6_gate.CAP), ("verdict2", n6_gate.CAP), ("verdict1", n6_gate.CAP),
                          ("packet", gate.PACKET_CAP)):
            with self.subTest(name=name):
                os.truncate(self.path(name), cap + 1)
                self.off(f"{name}_oversize")

    def test_packet_at_the_cap_is_read(self) -> None:
        os.truncate(self.path("packet"), gate.PACKET_CAP)
        self.off("packet_text")

    def test_neg_not_utf8_or_bom(self) -> None:
        for prefix, reason in ((b"\xff", "not_utf8"), (b"\xef\xbb\xbf", "bom")):
            for name in self.records:
                with self.subTest(name=name, reason=reason):
                    self.path(name).write_bytes(prefix + json.dumps(self.records[name]).encode("utf-8"))
                    self.off(f"{name}_{reason}")
                    self.put(name)
        for prefix in (b"\xff", b"\xef\xbb\xbf"):
            self.fill(prefix + self.filled.encode("utf-8"))
            self.off("packet_text")

    def test_neg_duplicate_key_in_a_complete_record(self) -> None:
        for name in self.records:
            with self.subTest(name=name):
                whole = json.dumps(self.records[name])
                self.path(name).write_text(whole[:-1] + ', "verdict": "pass"}', encoding="utf-8")
                self.off(f"{name}_duplicate_key")
                self.put(name)

    def test_neg_hostile_records_never_raise(self) -> None:
        for name in self.records:
            def check(text: str, name: str = name) -> None:
                self.path(name).write_text(text, encoding="utf-8")
                result = self.ask()
                self.assertFalse(result.on)
                self.assertTrue(result.reason.startswith((name, "error_")), result.reason)
            each(self, (*HOSTILE_JSON, deep_json(1000), "null", "{}", ""), check)
            self.put(name)

    def test_neg_bad_arguments_never_raise(self) -> None:
        fine = {"packet": self.path("packet"), "inputs": self.inputs,
                "verdicts": [self.path("verdict1"), self.path("verdict2")], "signature": self.path("signature")}
        self.assertTrue(gate.phase3_open(**fine))
        for key, value, reason in (("packet", None, "error_TypeError"), ("inputs", None, "error_TypeError"),
                                   ("verdicts", None, "error_TypeError"), ("signature", None, "error_TypeError"),
                                   ("verdicts", [None, None], "error_TypeError"),
                                   ("verdicts", "v1", "verdict_count"), ("verdicts", b"v1", "verdict_count")):
            with self.subTest(key=key, value=value):
                result = gate.phase3_open(**{**fine, key: value})  # type: ignore[arg-type]
                self.assertEqual((result.on, result.reason), (False, reason))
        for key in ("packet", "inputs", "signature"):
            each(self, HOSTILE_PATH_PARTS, lambda part, key=key: self.assertFalse(
                gate.phase3_open(**{**fine, key: f"{self.dir}/{part}"}).on))


class KeptAnswerTest(Record):
    """The "on" answer that the process keeps for the same bytes. ``builds`` counts the packets it builds."""

    def setUp(self) -> None:
        super().setUp()
        self.deny = self.dir / "deny.json"  # a copy: these tests change it
        self.deny.write_bytes(builder.dora_screen.DENY_PATH.read_bytes())
        self.code = [self.dir / "gate_copy.py", self.dir / "pack_copy.py"]
        for file, module in zip(self.code, (gate, pack), strict=True):
            file.write_bytes(Path(module.__file__).read_bytes())
        rebuild = mock.Mock(side_effect=gate._rebuild)
        for target, name, value in ((gate, "_rebuild", rebuild), (builder.dora_screen, "DENY_PATH", self.deny),
                                    (gate, "__file__", str(self.code[0])), (pack, "__file__", str(self.code[1]))):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.rebuild = rebuild

    def builds(self, ask: Callable[[], object] | None = None) -> int:
        """How often this question builds the packet."""
        before = self.rebuild.call_count
        (ask or self.ask)()
        return self.rebuild.call_count - before

    def keep(self) -> None:
        """An "on" answer is kept: the same question does not build."""
        self.assertTrue(self.ask().on)
        self.assertEqual(self.builds(), 0)

    def every_file(self) -> list[Path]:
        return [*map(self.path, FILES), *sorted(self.inputs.iterdir())]

    def test_neg_one_changed_byte_in_any_input_is_judged_anew(self) -> None:
        self.assertEqual(len(self.every_file()), 4 + len(self.files))
        for file in self.every_file():
            with self.subTest(file=file.name):
                old, st = file.read_bytes(), file.stat()
                self.keep()
                file.write_bytes(bytes([old[0] ^ 1]) + old[1:])
                os.utime(file, ns=(st.st_atime_ns, st.st_mtime_ns))  # the size and the time say nothing
                with mock.patch.object(gate, "_judge", wraps=gate._judge) as judge:
                    self.assertFalse(self.ask().on)
                self.assertEqual(judge.call_count, 1)
                file.write_bytes(old)

    def test_neg_changed_code_or_deny_list_is_judged_anew_and_not_kept(self) -> None:
        for file in (*self.code, self.deny):
            with self.subTest(file=file.name):
                old = file.read_bytes()
                self.keep()
                file.write_bytes(old + b"\n")
                self.assertEqual(self.builds(), 1)
                # other code than the loaded code keeps nothing; another deny list is one more input
                self.assertEqual(self.builds(), int(file != self.deny))
                file.write_bytes(old)

    def test_neg_an_extra_file_in_the_inputs_folder_is_judged_anew(self) -> None:
        for name in ("other.txt", "baseline.json.absent", "sub"):
            with self.subTest(name=name):
                self.keep()
                extra = self.inputs / name
                extra.mkdir() if name == "sub" else extra.write_bytes(b"")
                self.off("inputs_file_list")
                extra.rmdir() if name == "sub" else extra.unlink()

    def test_neg_a_missing_file_is_judged_anew(self) -> None:
        for file in self.every_file():
            with self.subTest(file=file.name):
                old = file.read_bytes()
                self.keep()
                file.unlink()
                self.assertFalse(self.ask().on)
                file.write_bytes(old)

    def test_neg_a_removed_signature_closes_at_the_next_question(self) -> None:
        self.keep()
        self.path("signature").unlink()
        self.off("signature_missing")

    def test_neg_a_link_in_place_of_a_file_is_not_answered_from_memory(self) -> None:
        aside = self.dir / "aside"
        for file in self.every_file():
            with self.subTest(file=file.name):
                self.keep()
                os.link(file, aside)  # the same bytes under a second name
                with mock.patch.object(gate, "_judge", wraps=gate._judge) as judge:
                    self.ask()
                    self.ask()
                self.assertEqual(judge.call_count, 2)
                aside.unlink()
        self.keep()
        self.inputs.rename(aside)  # the same folder behind a link
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(aside), str(self.inputs))
            self.addCleanup(os.rmdir, self.inputs)
        else:
            self.inputs.symlink_to(aside)
        self.off("inputs_link")

    def test_neg_unreadable_or_oversize_is_judged_anew(self) -> None:
        real = os.lstat
        for file in self.every_file():
            def denied(path: Path, name: str = file.name) -> os.stat_result:
                if Path(path).name == name:
                    raise PermissionError(13, "denied")
                return real(path)
            with self.subTest(file=file.name):
                self.keep()
                with mock.patch.object(n6_gate, "_lstat", denied):
                    self.assertFalse(self.ask().on)
        question = (self.path("packet"), self.inputs, [self.path("verdict1"), self.path("verdict2")],
                    self.path("signature"))
        self.assertIsNotNone(gate._state(*question))
        caps = {"packet.md": gate.PACKET_CAP, self.deny.name: gate.SOURCE_CAP, **pack.INPUT_CAPS}
        for file in (*self.every_file(), self.deny):
            with self.subTest(oversize=file.name):  # refused by its size
                old = file.read_bytes()
                os.truncate(file, caps.get(file.name, n6_gate.CAP) + 1)
                self.assertIsNone(gate._state(*question))
                file.write_bytes(old)
        for file in self.code:
            with self.subTest(file=file.name):
                self.keep()
                with mock.patch.object(gate, "SOURCE_CAP", file.stat().st_size - 1):
                    self.assertEqual(self.builds(), 1)

    def test_neg_a_refusal_is_never_kept(self) -> None:
        self.keep()
        self.put("verdict2", verdict="fail")
        for _ in range(2):
            self.assertEqual(self.builds(lambda: self.off("verdict2_not_pass")), 1)
        self.assertIsNone(gate._kept)
        self.put("verdict2")  # the bytes of the earlier "on": it is no longer the last answer
        self.assertEqual(self.builds(), 1)

    def test_neg_a_file_that_changes_during_the_judgement_is_not_kept(self) -> None:
        real = gate._check_signature

        def withdrawn(rec: dict[str, object], digest: str) -> None:
            real(rec, digest)
            self.path("signature").unlink()
        with mock.patch.object(gate, "_check_signature", withdrawn):
            self.assertTrue(self.ask().on)
        self.assertIsNone(gate._kept)
        self.off("signature_missing")

    def there_and_back(self, file: Path, refused: bytes) -> None:
        """The file holds ``refused``, and its valid bytes only while the judge reads: that "on" is not kept."""
        valid, real = file.read_bytes(), gate._judge

        def judge(*args: object) -> gate.Phase3:
            file.write_bytes(valid)
            try:
                return real(*args)
            finally:
                file.write_bytes(refused)
        file.write_bytes(refused)
        with mock.patch.object(gate, "_judge", judge):
            self.assertTrue(self.ask().on)
        self.assertIsNone(gate._kept)
        self.assertFalse(self.ask().on)
        file.write_bytes(valid)

    def test_neg_bytes_that_were_there_only_while_the_judge_read_are_not_kept(self) -> None:
        for name, changed in (("verdict1", {"verdict": "fail"}), ("verdict2", {"m9_false_pass": 1}),
                              ("signature", {"verdict": "fail"}), ("signature", {"signed_by": "other"})):
            with self.subTest(name=name, **changed):
                self.there_and_back(self.path(name), json.dumps({**self.records[name], **changed}).encode("utf-8"))
        for file in self.every_file():
            with self.subTest(file=file.name):
                old = file.read_bytes()
                self.there_and_back(file, bytes([old[0] ^ 1]) + old[1:])

    def withheld(self) -> bytes:
        """A deny list that refuses the record, which names ZORGWORD1; the list on disk does not withhold it."""
        self.load(*made(outside(slice_id="ZORGWORD1")))
        self.assertIn("ZORGWORD1", self.path("packet").read_text(encoding="utf-8"))
        return json.dumps({"version": 1, "shapes": [], "words": ["zorgword"]}).encode("ascii")

    def test_neg_a_deny_list_that_was_there_only_while_the_judge_read_is_not_kept(self) -> None:
        self.there_and_back(self.deny, self.withheld())

    def test_neg_the_packet_is_built_with_the_deny_list_that_was_hashed(self) -> None:
        refused, plain, real = self.withheld(), self.deny.read_bytes(), gate._read_deny
        self.deny.write_bytes(refused)

        def read(seen: dict[str, str]) -> object:
            deny = real(seen)
            self.deny.write_bytes(plain)  # a later read of the file would find the list that lets the packet pass
            return deny
        with mock.patch.object(gate, "_read_deny", read), mock.patch.object(gate, "_rebuild", _REAL_REBUILD):
            self.off("packet_text")

    def test_neg_a_record_with_a_second_name_while_the_judge_read_is_not_kept(self) -> None:
        real, aside = gate._judge, self.dir / "aside"
        for name in ("verdict1", "verdict2", "signature"):
            def judge(*args: object, name: str = name) -> gate.Phase3:
                os.link(self.path(name), aside)
                try:
                    return real(*args)
                finally:
                    aside.unlink()
            with self.subTest(name=name), mock.patch.object(gate, "_judge", judge):
                self.assertTrue(self.ask().on)
                self.assertIsNone(gate._kept)

    def test_neg_no_copy_of_a_record_or_of_the_deny_list_is_judged(self) -> None:
        # A copy in a temp folder could be changed between its write and its read: here every such copy gets the
        # valid bytes, while the file itself holds refused ones.
        real = Path.write_bytes
        files = [(self.path(tag), json.dumps({**self.records[tag], "verdict": "fail"}).encode("utf-8"))
                 for tag in ("verdict1", "verdict2", "signature")]
        for file, refused in [*files, (self.deny, self.withheld())]:
            with self.subTest(file=file.name):
                valid = file.read_bytes()
                file.write_bytes(refused)
                with mock.patch.object(Path, "write_bytes",
                                       lambda path, raw: real(path, valid if raw == refused else raw)):
                    self.assertFalse(self.ask().on)
                self.assertIsNone(gate._kept)
                file.write_bytes(valid)
        self.assertTrue(self.ask().on)

    def test_neg_an_oversize_deny_list_is_refused(self) -> None:
        os.truncate(self.deny, gate.SOURCE_CAP + 1)
        self.off("deny_list_oversize")

    def test_neg_only_one_answer_is_kept(self) -> None:
        self.keep()
        first = gate._kept
        self.put("verdict2", judge="chatgpt")
        self.keep()
        self.assertNotEqual(gate._kept, first)
        self.put("verdict2")
        self.assertEqual(self.builds(), 1)

    def test_neg_other_paths_or_forms_of_the_question_are_judged(self) -> None:
        names = [self.path("packet"), self.inputs, ["a", "b"], self.path("signature")]
        for name, copy_of in (("a", "verdict1"), ("b", "verdict2"), ("c", "signature")):
            (self.dir / name).write_bytes(self.path(copy_of).read_bytes())
        with contextlib.chdir(self.dir):
            self.assertTrue(gate.phase3_open(*names).on)
            self.assertEqual(self.builds(lambda: gate.phase3_open(*names)), 0)
            result = gate.phase3_open(names[0], names[1], "ab", names[3])  # type: ignore[arg-type]
            self.assertEqual((result.on, result.reason), (False, "verdict_count"))
            self.assertTrue(gate.phase3_open(*names).on)
            self.assertEqual(self.builds(lambda: gate.phase3_open(*names[:3], self.dir / "c")), 1)

    def test_neg_a_gate_that_cannot_read_its_own_source_keeps_nothing(self) -> None:
        spec = importlib.util.spec_from_file_location("n6_phase3_gate_blind", ROOT / "scripts" / "n6_phase3_gate.py")
        blind = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {spec.name: blind}), \
                mock.patch.object(n6_gate, "_lstat", side_effect=PermissionError(13, "denied")):
            spec.loader.exec_module(blind)
        self.assertIsNone(blind._LOADED)
        with mock.patch.object(gate, "_LOADED", blind._LOADED):
            self.assertEqual([self.builds(), self.builds()], [1, 1])

    def test_the_same_files_are_not_built_twice(self) -> None:
        self.assertEqual([self.builds() for _ in range(4)], [1, 0, 0, 0])

    def test_the_kept_answer_equals_the_fresh_one(self) -> None:
        fresh = self.ask()
        self.assertEqual(self.builds(lambda: self.assertEqual(self.ask(), fresh)), 0)
        gate._kept = None
        self.assertEqual(self.ask(), fresh)
        self.assertEqual(fresh, gate.Phase3(True, "signed", hashlib.sha256(self.filled.encode("utf-8")).hexdigest()))


if __name__ == "__main__":
    unittest.main()
