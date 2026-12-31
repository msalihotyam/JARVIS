"""N6GROUPDRILL1: the hand-back rehearsal and its receipt. Temp files only, no real N6 file."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import random
import runpy
import stat
import sys
import tempfile
import tracemalloc
import unittest
from collections import UserString
from datetime import datetime, timedelta, timezone, tzinfo
from enum import Enum
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from jarvis import n6_intseq as intseq
from tests.test_n6_takeover import GOOD_E8, signed_check

ROOT = Path(__file__).resolve().parents[1]


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


gate = _load("n6_group_gate")
drill = _load("n6_group_drill")

GROUP, PORT = "R19R20", "ffrehearse"
NOW = datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
SHA = "a" * 40
AGREE = {"status": "pass", "conveyor": "pass"}
UNKNOWN = {"status": "unknown", "conveyor": "pass"}
OTHER = {"status": "pass", "conveyor": "refused"}
BLOCKED = {"report": "S1", "kind": "blocked", "status": "BLOCKED"}  # a reader event that is judged
PASSED = {"report": "S1", "kind": "pass", "status": "PASS"}  # and one that is not
RECEIPT = {"group": GROUP, "passed": True, "kind": "rehearsal", "lost": 0, "doubled": 0,
           "ts": NOW.isoformat()}


def cleanup_inputs():
    return {"lanes": [{"lane": "L1", "worktree": "C:\\dev\\JARVIS\\.claude\\worktrees\\L1",
                       "branch": "worktree-L1", "head": SHA, "status": "PASS",
                       "finished_ts": (NOW - timedelta(hours=2)).isoformat()}],
            "main_shas": [SHA],
            "evidence": {"L1": {"report": True, "receipt": "INT PICKS a..", "merged": True}},
            "events": [{"event": "cleanup", "lane": "L1", "result": "removed"}],
            "now": NOW.isoformat(), "timeout_s": 3600, "root": "C:\\dev\\JARVIS"}


def event(eid, inputs=AGREE, port=PORT):
    return json.dumps({"event_id": eid, "origin": "live", "inputs": {port: inputs}}, sort_keys=True)


def respaced(eid):
    """The same event as ``event(eid)`` with other spaces and another key order."""
    return json.dumps(dict(reversed(json.loads(event(eid)).items())), separators=(" , ", " : "))


def clean(count=6, inputs=AGREE, port=PORT):
    return [event(f"e{number}", inputs, port) for number in range(count)]


class Zone(tzinfo):
    def __init__(self, offset):
        self.offset = offset

    def utcoffset(self, _):
        if isinstance(self.offset, Exception):
            raise self.offset
        return self.offset


def escaped(which, upper=False):
    """The JSON key "event_id" with the letters at the positions ``which`` written as \\u00XX."""
    form = "\\u%04X" if upper else "\\u%04x"
    return '"' + "".join(form % ord(c) if at in which else c for at, c in enumerate("event_id")) + '"'


class FakeTime:
    """The ``time`` module of the drill: it moves only when somebody sleeps."""
    def __init__(self, wall=0.0, on_sleep=lambda: None):
        self.now, self.wall, self.on_sleep = 0.0, wall, on_sleep

    def monotonic(self):
        return self.now

    def time(self):
        return self.wall + self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > 100:
            raise AssertionError("the wait has no end")
        self.on_sleep()


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="n6drill-test-")
        self.addCleanup(temp.cleanup)
        self.top = Path(os.path.realpath(temp.name))  # TEMP may be a short name, the drill uses the real path
        self.root, self.receipts = self.top / "work", self.top / "drills"
        self.root.mkdir()
        self.receipts.mkdir()
        self.inbox = self.top / "inbox.jsonl"
        self.target = self.receipts / f"{GROUP}.json"
        self.fill(clean())

    def fill(self, lines):
        self.inbox.write_bytes(("\n".join(lines) + "\n").encode("utf-8"))

    def run_drill(self, group=GROUP, **over):
        args = {"root": self.root, "inbox": self.inbox, "receipts": self.receipts, "now": NOW, **over}
        return drill.rehearse(group, **args)

    def live_receipt(self):
        """The receipt of a real hand-back, which this tool cannot write; its bytes."""
        self.target.write_bytes(json.dumps({**RECEIPT, "kind": "live"}).encode("ascii"))
        return self.target.read_bytes()

    def left_as_it_is(self, raw):
        self.target.write_bytes(raw)
        self.refused(self.run_drill(), "existing receipt is unreadable")
        self.assertEqual(self.target.read_bytes(), raw)

    def link(self, place, to):
        if os.name == "nt":
            import _winapi  # a junction needs no special right, a symlink does
            _winapi.CreateJunction(str(to), str(place))
        else:
            os.symlink(to, place)

    def on_disk(self, group=GROUP):
        return json.loads((self.receipts / f"{group}.json").read_bytes())

    def refused(self, result, why):
        self.assertIsInstance(result, drill.Refused)
        self.assertIn(why, result.reason)
        self.assertEqual(list(self.root.iterdir()), [])

    def refused_empty(self, result, why):
        self.refused(result, why)
        self.assertEqual(list(self.receipts.iterdir()), [])

    def refused_after(self, result, why):
        """Refused after the retraction: the receipt says passed False."""
        self.refused(result, why)
        self.assertEqual(list(self.receipts.iterdir()), [self.target])
        self.assertEqual(self.on_disk(), {**RECEIPT, "passed": False})

    def gate_says(self):
        """The hand-over gate's answer when the receipt on disk is all that can stop it."""
        rows = [{"group": GROUP, "event_id": f"s{n}", "n6_decision": "fix",
                 "conveyor_decision": "fix", "safe": True, "origin": "live"} for n in range(5)]
        earlier = gate.GROUPS[:gate.GROUPS.index(GROUP)]
        return signed_check(gate, rows, {GROUP: GOOD_E8}, [self.on_disk()], earlier)[GROUP]

    @contextlib.contextmanager
    def inbox_handles(self):
        real, opened = os.open, []

        def spy(path, *args, **kw):
            fd = real(path, *args, **kw)
            if path == self.inbox:
                opened.append(fd)
            return fd
        with mock.patch.object(drill.os, "open", spy):
            yield opened

    def fails_with(self, lost, doubled):
        result = self.run_drill()
        self.assertIsInstance(result, drill.Drill)
        self.assertEqual(self.on_disk(), {**RECEIPT, "passed": False, "lost": lost, "doubled": doubled})
        return result


class NamedTests(Base):
    def test_neg_lost_event_fails(self):
        def forgets_claimed(group, copy, ledger):
            claimed = {json.loads(line)[0] for line in ledger.read_text("ascii").splitlines()}
            drill._mark(ledger, [(eid, "conveyor", "done")
                                 for eid, _ in drill._open(group, copy, ledger) if eid not in claimed])
        with mock.patch.object(drill, "_conveyor_run", forgets_claimed):
            self.fails_with(lost=1, doubled=0)

    def test_neg_doubled_event_fails(self):
        def redoes_everything(group, copy, ledger):
            events = drill._events(drill._rows(copy), GROUP)
            drill._mark(ledger, [(eid, "conveyor", "done") for eid in events])
        with mock.patch.object(drill, "_conveyor_run", redoes_everything):
            self.fails_with(lost=0, doubled=3)

    def test_neg_undecided_event_counts_as_lost(self):
        for position in (0, 3, 5):  # before, during and after the switch
            lines = clean()
            lines[position] = event(f"e{position}", UNKNOWN)
            self.fill(lines)
            with self.subTest(position=position):
                self.fails_with(lost=1, doubled=0)

    def test_neg_rehearsal_not_labelled_live(self):
        self.assertEqual(self.run_drill().receipt["kind"], "rehearsal")
        self.assertEqual(self.on_disk()["kind"], "rehearsal")

    def test_neg_unknown_group_refused(self):
        for bad in ("R99", "", "../x", None, 3, ["R21"]):
            with self.subTest(bad=bad):
                self.refused_empty(self.run_drill(bad), "unknown group")

    def test_neg_receipt_not_overwritten_by_a_worse_shape(self):
        before = self.live_receipt()
        self.refused(self.run_drill(), "does not replace a live receipt")
        self.assertEqual(self.target.read_bytes(), before)

    def test_clean_drill_passes(self):
        inbox = self.inbox.read_bytes()
        result = self.run_drill()
        self.assertEqual((result.receipt, result.n6, result.conveyor), (RECEIPT, 3, 3))
        self.assertIsNone(result.reason)
        self.assertEqual(self.on_disk(), RECEIPT)
        self.assertEqual(list(self.root.iterdir()), [])
        self.assertEqual([path.name for path in self.receipts.iterdir()], [f"{GROUP}.json"])
        self.assertEqual(self.inbox.read_bytes(), inbox)

    def test_receipt_accepted_by_the_gate(self):
        self.run_drill()
        self.assertEqual(self.gate_says()[0], gate.READY)
        self.fill(clean()[:-1] + [event("e5", UNKNOWN)])
        self.run_drill()
        verdict, reasons = self.gate_says()
        self.assertEqual(verdict, gate.NOT_READY)
        self.assertEqual(len(reasons), 1)

    def test_neg_conflicting_id_is_one_lost_event_in_any_order(self):
        row = json.loads(event("e0"))
        other = event("e0", OTHER)
        cases = {"other inputs": [other], "other inputs twice": [other, other],
                 "other inputs and repeats": [other, event("e0"), respaced("e0")],
                 "other origin": [json.dumps({**row, "origin": "copy"})],
                 "torn": ['{"event_id": "e0", "origin'],
                 "torn and other inputs": ['{"event_id": "e0", "origin', other],
                 "extra key": [json.dumps({**row, "note": 1})],
                 "not a number": [event("e0").replace('"pass"', "NaN", 1)]}
        for name, extra in cases.items():
            lines = [*clean(), *extra]
            orders = [lines, lines[::-1], [*extra, *clean()]]
            orders += [random.Random(seed).sample(lines, len(lines)) for seed in range(3)]
            for number, order in enumerate(orders):
                self.fill(order)
                with self.subTest(name, order=number):
                    result = self.fails_with(lost=1, doubled=0)
                    split = (2, 3) if name.startswith("other") else (0, 0)  # the rest cannot be read
                    self.assertEqual((result.n6, result.conveyor), split)

    def test_neg_conflicting_id_is_never_replayed(self):
        seen = []

        def judge(inputs):
            seen.append(inputs["mark"])
            return ("agree", "")
        lines = [event(f"e{number}", {"mark": f"e{number}"}) for number in range(6)]
        lines += [event("e0", {"mark": "e0 again"})]
        for seed in range(8):
            seen.clear()
            self.fill(random.Random(seed).sample(lines, len(lines)))
            with self.subTest(seed=seed), mock.patch.dict(drill._ADAPTERS, {GROUP: {PORT: judge}}):
                self.fails_with(lost=1, doubled=0)
                self.assertEqual(sorted(seen), ["e1", "e2", "e3", "e4", "e5"])

    def test_neg_doubtful_row_is_lost_before_the_port_skip(self):
        def row(eid, inputs, origin="live"):
            return json.dumps({"event_id": eid, "origin": origin, "inputs": inputs})
        doubts = {"origin null, no port": ({}, None), "origin null, other port": ({"reader": {}}, None),
                  "origin a number": ({"reader": {}}, 5), "no port": ({}, "live"),
                  "unknown port": ({"nosuch": {}}, "live"),
                  "known and unknown port": ({"reader": {}, "nosuch": {}}, "live"),
                  "other port without inputs": ({"reader": None}, "live")}
        for name, (inputs, origin) in doubts.items():
            for eid in ("e0", "e9"):  # seen already, new
                line = row(eid, inputs, origin)
                for order in ([*clean(), line], [line, *clean()]):
                    self.fill(order)
                    with self.subTest(name, eid=eid, first=order[0] == line):
                        result = self.fails_with(lost=1, doubled=0)
                        self.assertEqual((result.n6, result.conveyor), (0, 0))
        for eid in (None, 5, " ", ["e0"]):
            for inputs in ({"reader": {}}, {}):
                self.fill([*clean(), row(eid, inputs)])
                with self.subTest("no usable id", eid=eid, inputs=inputs):
                    result = self.fails_with(lost=1, doubled=0)
                    self.assertEqual((result.n6, result.conveyor), (0, 0))

    def test_neg_escaped_key_on_a_torn_line_is_lost_and_never_replayed(self):
        seen = []

        def judge(inputs):
            seen.append(inputs["mark"])
            return ("agree", "")
        good = [event(f"e{number}", {"mark": f"e{number}"}) for number in range(6)]
        keys = [escaped({at}, upper) for at in range(8) for upper in (False, True)]
        keys += [escaped(set(range(8)), upper) for upper in (False, True)]
        for key in keys:
            self.assertIn("\\u00", key)
            self.assertEqual(json.loads(key), "event_id")
            for line in ("{" + key + ':"e0",', "{" + key + ' : "e0", "origin": "li'):
                seen.clear()
                self.fill([*good, line])
                with self.subTest(line), mock.patch.dict(drill._ADAPTERS, {GROUP: {PORT: judge}}):
                    result = self.fails_with(lost=1, doubled=0)
                    self.assertEqual((result.n6, result.conveyor, seen), (0, 0, []))

    def test_neg_event_inside_another_shape_is_lost_and_never_replayed(self):
        one, two = event("e0"), event("e1")
        for line in (f"[{one}]", f"[[{one}]]", f'{{"event": {one}}}', f'{{"event_id": "e0", "rows": [{one}]}}'):
            self.fill([*clean(), line])
            with self.subTest(line):
                result = self.fails_with(lost=1, doubled=0)
                self.assertEqual((result.n6, result.conveyor), (0, 0))
        self.fill([*clean(), f"[{one}, {two}]"])
        self.fails_with(lost=1, doubled=0)

    def test_a_key_that_only_looks_like_event_id_names_nobody(self):
        for key in ('"\\\\u0065vent_id"', '"\\U0065vent_id"', '"my_event_id"', '"event_ids"'):
            self.fill([*clean(), "{" + key + ': "e0", "ori'])
            with self.subTest(key):
                result = self.fails_with(lost=1, doubled=0)
                self.assertEqual((result.n6, result.conveyor), (0, 0))

    def test_counts_add_up_for_random_orders(self):
        rng = random.Random(20261222)
        for number in range(60):
            good, bad, torn = rng.randint(3, 9), rng.randint(0, 4), rng.choice((0, 0, 1, 2, 3))
            lines = [rng.choice((event, respaced))(f"g{one}") for one in range(good)
                     for _ in range(rng.randint(1, 3))]
            for one in range(bad):
                eid = f"b{one}"
                lines += rng.choice(([event(eid), event(eid, OTHER)], [event(eid, UNKNOWN)]))
            lines += rng.choices(("{", "[]", "5", '{"event_id": 5}', "\u00a0", '{"event_id": "g0", "inp',
                                  json.dumps({**json.loads(event("g0")), "note": 1})), k=torn)
            lines.append(event("g0", {}, "reader"))
            rng.shuffle(lines)
            self.fill(lines)
            result = self.run_drill()
            with self.subTest(number=number):
                lost, doubled = result.receipt["lost"], result.receipt["doubled"]
                self.assertEqual((result.n6 + result.conveyor, lost, doubled),
                                 (0, torn, 0) if torn else (good, bad, 0))
                self.assertIs(result.receipt["passed"], bad + torn == 0)

    def test_neg_receipt_not_written_when_counts_do_not_add_up(self):
        conveyor_run, tally = drill._conveyor_run, drill._tally

        def adds_a_ghost(group, copy, ledger):
            conveyor_run(group, copy, ledger)
            drill._mark(ledger, [("ghost", "conveyor", "done")])

        def forgets_one(ids, done):
            counts = tally(ids, done)
            return {**counts, "n6": counts["n6"] - 1}
        for name, wrong in (("_conveyor_run", adds_a_ghost), ("_tally", forgets_one)):
            with self.subTest(name), mock.patch.object(drill, name, wrong):
                self.refused_after(self.run_drill(), "do not add up to 6")

    def test_neg_utf16_receipt_refused(self):
        for encoding in ("utf-16", "utf-16-le", "utf-32", "utf-8-sig"):
            with self.subTest(encoding):
                self.left_as_it_is(json.dumps(RECEIPT).encode(encoding))

    def test_neg_receipt_value_types_checked(self):
        numbers = (-1, True, 1.0, "0", None, 10 ** 9 + 1)
        for key, values in {"passed": ("yes", 1, None), "lost": numbers, "doubled": numbers,
                            "kind": (["live"], None), "group": (None,),
                            "ts": (None, 5, "", "not a time", "2026-12-22T09:00:00")}.items():
            for bad in values:
                with self.subTest(key=key, bad=bad):
                    self.left_as_it_is(json.dumps({**RECEIPT, "passed": False, key: bad}).encode())
        self.target.write_bytes(json.dumps({**RECEIPT, "passed": False, "lost": 10 ** 9}).encode())
        self.assertEqual(self.run_drill().receipt, RECEIPT)  # the largest valid one is replaced

    def test_neg_nan_refused(self):
        row = event("e5", {**AGREE, "n": 0})
        for value, lost in (("1.5", 0), ("NaN", 1), ("Infinity", 1), ("-Infinity", 1), ("1e400", 1)):
            self.fill([*clean(5), row.replace('"n": 0', f'"n": {value}')])
            with self.subTest(value):
                self.assertEqual(self.run_drill().receipt["lost"], lost)

    def test_neg_blank_line_is_lost(self):
        for blank in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x1f", "\x85", "\xa0", "\u2028", "\u3000",
                      "", " ", "\t", "\r", " \t\r"):
            self.fill([*clean(), blank])
            with self.subTest(blank=blank):
                self.fails_with(lost=1, doubled=0)

    def test_neg_str_enum_and_userstring_group_refused(self):
        class Name(str, Enum):
            GROUP = "R19R20"

        class Text(str):
            pass
        for bad in (Name.GROUP, Text(GROUP), UserString(GROUP)):
            with self.subTest(type(bad).__name__):
                self.refused_empty(self.run_drill(bad), "unknown group")

    def test_neg_two_writers_one_wins(self):
        read, second = drill._read, []
        self.target.write_bytes(json.dumps(RECEIPT).encode())

        def read_then_second_caller(path, cap):
            raw = read(path, cap)
            if path == self.target and not second:  # between the check and the replace
                second.append(None)
                second.append(self.run_drill())
            return raw
        with mock.patch.object(drill, "time", FakeTime()):
            with mock.patch.object(drill, "_read", read_then_second_caller):
                self.assertTrue(self.run_drill().receipt["passed"])
            self.refused(second[1], "is taken")
            self.assertEqual(self.on_disk(), RECEIPT)
            self.assertIsInstance(self.run_drill(), drill.Drill)  # the lock is free again


class InboxTests(Base):
    def test_every_line_that_cannot_be_trusted_counts_as_lost(self):
        row = json.loads(event("x"))
        cases = {"not json": "{", "not an object": "[]", "a number": "5", "deep": "[" * 100_000,
                 "extra key": json.dumps({**row, "note": 1}),
                 "missing key": json.dumps({"event_id": "x", "inputs": row["inputs"]}),
                 "twice the same key": event("x")[:-1] + ', "origin": "live"}',
                 "inputs not a dict": json.dumps({**row, "inputs": [PORT]}),
                 "inputs without a port": json.dumps({**row, "inputs": []}),
                 "id not text": json.dumps({**row, "event_id": 5}),
                 "id a list": json.dumps({**row, "event_id": ["x"]}),
                 "id blank": json.dumps({**row, "event_id": " "}),
                 "torn, id is no JSON text": '{"event_id": "a\\x", "ori',
                 "origin not text": json.dumps({**row, "origin": None}),
                 "one id, two contents": event("e0", {"status": "pass", "conveyor": "refused"})}
        for name, line in cases.items():
            self.fill([*clean(), line])
            with self.subTest(name):
                self.fails_with(lost=1, doubled=0)

    def test_two_lines_with_the_same_blank_id_are_two_lost_events(self):
        blank = json.dumps({**json.loads(event("x")), "event_id": " "})
        self.fill([*clean(), blank, blank])
        self.fails_with(lost=2, doubled=0)

    def test_repeats_and_other_groups_are_not_counted(self):
        self.fill([*clean(), event("e0"), respaced("e1"), event("r1", {}, "reader")])
        result = self.run_drill()
        self.assertEqual((result.receipt, result.n6 + result.conveyor), (RECEIPT, 6))

    def test_an_event_the_adapter_raises_on_is_lost(self):
        def judge(inputs):
            if inputs["status"] == "boom":
                raise RuntimeError("boom")
            return ("agree", "")
        self.fill([*clean(), event("bad", {"status": "boom"})])
        with mock.patch.dict(drill._ADAPTERS, {GROUP: {PORT: judge}}):
            self.fails_with(lost=1, doubled=0)

    def test_a_verdict_that_is_no_decision_is_lost(self):
        def judge(inputs):
            return (inputs["verdict"], "")
        self.fill([*clean(inputs={"verdict": "agree"}), event("bad", {"verdict": "unsure"})])
        with mock.patch.dict(drill._ADAPTERS, {GROUP: {PORT: judge}}):
            self.fails_with(lost=1, doubled=0)

    def test_a_disagreement_is_handled(self):
        self.fill(clean(inputs={"status": "pass", "conveyor": "refused"}))
        self.assertTrue(self.run_drill().receipt["passed"])

    def test_too_few_events_refused(self):
        self.fill(clean(2))
        self.refused_after(self.run_drill(), "needs 3")
        self.fill(clean(3))
        self.assertTrue(self.run_drill().receipt["passed"])

    def test_inbox_that_is_not_a_plain_small_file_refused(self):
        why = "not a readable plain file"
        for bad in (self.top / "none.jsonl", self.root, None, 5.5, "a\0b"):
            with self.subTest(bad=bad):
                self.refused_empty(self.run_drill(inbox=bad), why)

    def test_inbox_over_the_cap_refused(self):
        size = self.inbox.stat().st_size
        with mock.patch.object(drill, "INBOX_MAX_BYTES", size - 1):
            self.refused_after(self.run_drill(), "size cap")
        with mock.patch.object(drill, "INBOX_MAX_BYTES", size):
            self.assertTrue(self.run_drill().receipt["passed"])
        real, sizes = os.fdopen, []

        @contextlib.contextmanager
        def counted(*args, **kw):
            with real(*args, **kw) as handle:
                yield SimpleNamespace(read=lambda *size: sizes.append(size) or handle.read(*size))
        with mock.patch.object(drill.os, "fdopen", counted):
            self.assertIsNone(drill._read(self.inbox, 10))
        self.assertEqual(sizes, [(11,)])  # never more than one byte over the cap

    def test_a_long_id_in_a_torn_line_does_not_cost_many_times_its_size(self):
        size = 2 ** 20
        line = b'{"event_id": "' + b"a" * size + b'", "origin\n'
        tracemalloc.start()
        try:
            self.assertEqual(drill._bad_lines(line, GROUP), (1, 1))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 10 * size)

    def test_linked_or_swapped_inbox_refused(self):
        real = os.lstat
        own, other = real(self.inbox), real(__file__)

        def fake(**over):
            values = {"st_mode": own.st_mode, "st_ino": own.st_ino, "st_dev": own.st_dev,
                      "st_file_attributes": 0, "st_nlink": 1, **over}
            return lambda path, **kw: (SimpleNamespace(**values) if path == self.inbox
                                       else real(path, **kw))
        for name, over in {"link": {"st_file_attributes": stat.FILE_ATTRIBUTE_REPARSE_POINT},
                           "swapped": {"st_ino": other.st_ino},
                           "other disk": {"st_dev": own.st_dev + 1}}.items():
            check = self.refused_empty if name == "link" else self.refused_after  # a link is seen first
            with self.subTest(name), mock.patch.object(drill.os, "lstat", fake(**over)):
                check(self.run_drill(), "not a readable plain file")

    def test_real_event_shapes_of_other_groups(self):
        for group, port, inputs in (("R26", "reader", BLOCKED), ("R21", "cleanup", cleanup_inputs())):
            self.fill(clean(inputs=inputs, port=port))
            with self.subTest(group):
                self.assertEqual(self.run_drill(group).receipt, {**RECEIPT, "group": group})
        broken = {**cleanup_inputs(), "main_shas": None}
        self.fill([*clean(inputs=cleanup_inputs(), port="cleanup"), event("bad", broken, "cleanup")])
        self.assertEqual(self.run_drill("R21").receipt["lost"], 1)

    def test_every_gate_group_has_an_adapter(self):
        self.assertEqual(set(drill._ADAPTERS), {*gate.GROUPS, gate.RETIRED})
        for group in (*gate.GROUPS, gate.RETIRED):
            with self.subTest(group):
                self.assertGreaterEqual(len(drill._ADAPTERS[group]), 1)
        self.assertEqual({(port, group, judge) for group, ports in drill._ADAPTERS.items()
                          for port, judge in ports.items()}, set(drill.PORTS))


class FolderAndReceiptTests(Base):
    def test_folders_must_be_plain_folders(self):
        for name, why in (("root", "root is not"), ("receipts", "receipt folder is not")):
            for bad in (self.top / "none", self.inbox, None, 5.5, "a\0b"):
                with self.subTest(name=name, bad=bad):
                    self.refused_empty(self.run_drill(**{name: bad}), why)

    def test_linked_folder_refused(self):
        real = os.lstat
        for name, folder in (("root", self.root), ("receipts", self.receipts)):
            fake = SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            with self.subTest(name), mock.patch.object(
                    drill.os, "lstat", lambda path, _f=folder, _s=fake, **kw: _s if path == _f else real(path, **kw)):
                result = self.run_drill()
            self.refused_empty(result, "is not a plain folder")

    def swap(self, folder, link=False):
        """Put another folder (or a link to the first one) in place of ``folder``."""
        moved = folder.with_name(folder.name + "-moved")
        folder.rename(moved)
        if not link:
            folder.mkdir()
            return moved
        self.link(folder, moved)
        self.addCleanup(os.unlink, folder)
        return moved

    def theirs(self):
        """A lock that somebody else left in the folder which has the receipts' name now."""
        lock = self.receipts / f"{GROUP}.lock"
        lock.write_bytes(b"theirs")
        os.utime(lock, (1000, 1000))
        return lock

    def swapped_during_the_replay(self, link):
        real, old = drill._play, self.receipts / f"{GROUP}.lock"

        def play(*args):
            counts = real(*args)
            if os.name == "nt":  # the lock is held during the replay, and an open file keeps its folder
                self.assertRaises(PermissionError, self.swap, self.receipts, link)
            else:
                self.swap(self.receipts, link)
                self.theirs()
            return counts
        with mock.patch.object(drill, "_play", play):
            result = self.run_drill()
        if os.name == "nt":
            self.assertEqual((result.receipt, list(self.receipts.iterdir())), (RECEIPT, [self.target]))
        else:
            self.refused(result, "the receipt folder was swapped")
            self.assertEqual(list(self.receipts.iterdir()), [old])
            self.assertEqual(old.read_bytes(), b"theirs")

    def test_neg_receipt_folder_swapped_during_the_replay(self):
        self.swapped_during_the_replay(link=False)

    def test_neg_receipt_folder_swapped_for_a_link_during_the_replay(self):
        self.swapped_during_the_replay(link=True)

    def test_neg_receipt_folder_swapped_while_waiting_for_the_lock(self):
        lock, moved = self.receipts / f"{GROUP}.lock", []
        lock.write_bytes(drill.LOCK_MARK)
        os.utime(lock, (1000, 1000))
        clock = FakeTime(wall=1000.0, on_sleep=lambda: moved or moved.append(self.swap(self.receipts)))
        with mock.patch.object(drill, "time", clock):
            self.refused_empty(self.run_drill(), "its folder was swapped")
        self.assertEqual([p.name for p in moved[0].iterdir()], [lock.name])

    def test_neg_receipt_folder_swapped_right_before_the_lock_is_made(self):
        def take(lock, first, *_):
            self.swap(self.receipts)
            return os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with mock.patch.object(drill, "_take_lock", take):
            self.refused_empty(self.run_drill(), "the receipt folder was swapped")

    def swapped_right_before_the_takeover(self, link):
        real, lock, swapped = os.open, self.receipts / f"{GROUP}.lock", []

        def opened(path, *args, **kw):
            if path == lock and not swapped:
                swapped.append(self.swap(self.receipts, link))
                self.theirs()
            return real(path, *args, **kw)
        with mock.patch.object(drill.os, "open", opened), mock.patch.object(drill, "time", FakeTime(wall=5000.0)):
            self.refused(self.run_drill(), "its folder was swapped")
        self.assertEqual(len(swapped), 1)
        self.assertEqual(lock.read_bytes(), b"theirs")

    def test_neg_receipt_folder_swapped_right_before_the_takeover(self):
        self.swapped_right_before_the_takeover(link=False)

    def test_neg_receipt_folder_swapped_for_a_link_right_before_the_takeover(self):
        self.swapped_right_before_the_takeover(link=True)

    def test_neg_receipt_folder_swapped_right_before_the_release(self):
        real, take, held, swapped = os.close, drill._take_lock, [], []

        def taken(*args):
            held.append(take(*args))
            return held[0]

        def closed(handle):
            real(handle)
            if handle in held and not swapped:
                swapped.append(self.swap(self.receipts))
                self.theirs()
        with mock.patch.object(drill, "_take_lock", taken), mock.patch.object(drill.os, "close", closed):
            self.assertIsInstance(self.run_drill(), drill.Drill)
        self.assertTrue((swapped[0] / self.target.name).exists())
        self.assertEqual((self.receipts / f"{GROUP}.lock").read_bytes(), b"theirs")

    def test_neg_link_above_the_receipts_pointed_elsewhere(self):
        for step in ("_play", "_old_receipt"):
            here, there, above = (self.top / f"{step}-{name}" for name in ("here", "there", "above"))
            for folder in (here, there):
                (folder / "drills").mkdir(parents=True)
            self.assertIsInstance(self.run_drill(receipts=there / "drills"), drill.Drill)
            (there / "drills" / f"{GROUP}.lock").write_bytes(b"theirs")
            before = {file.name: file.read_bytes() for file in (there / "drills").iterdir()}
            self.link(above, here)
            self.addCleanup(os.unlink, above)
            real = getattr(drill, step)

            def pointed(*args, _real=real, _above=above, _there=there):
                result = _real(*args)
                os.unlink(_above)
                self.link(_above, _there)
                return result
            with self.subTest(step), mock.patch.object(drill, step, pointed):
                self.assertIsInstance(self.run_drill(receipts=above / "drills"), drill.Drill)
                self.assertEqual([file.name for file in (here / "drills").iterdir()], [self.target.name])
                self.assertEqual({file.name: file.read_bytes() for file in (there / "drills").iterdir()}, before)

    def test_neg_receipt_folder_cannot_go_during_the_replay(self):
        real = drill._play

        def play(*args):
            counts = real(*args)
            self.assertRaises(OSError, self.receipts.rmdir)  # the held lock is in it
            return counts
        with mock.patch.object(drill, "_play", play):
            self.assertEqual(self.run_drill().receipt, RECEIPT)
        self.assertEqual(self.on_disk(), RECEIPT)

    def test_neg_root_swapped_while_the_inbox_is_read(self):
        real, before = drill._hold, self.root.with_name("before")

        def read(*args):
            raw = real(*args)
            self.root.rename(before)
            self.root.write_bytes(b"")
            return raw
        with mock.patch.object(drill, "_hold", read):
            result = self.run_drill()
        self.assertIsInstance(result, drill.Refused)
        self.assertIn("root is not a plain folder", result.reason)
        self.assertEqual(list(before.iterdir()), [])
        self.assertEqual(self.on_disk(), {**RECEIPT, "passed": False})

    def test_now_must_carry_a_time_zone(self):
        zones = (None, tzinfo(), Zone(None), Zone(RuntimeError("no clock")), Zone(5))
        long = SimpleNamespace(isoformat=lambda: f"2026-12-22T09:00:00.{'1' * 5000}+00:00")
        for bad in (*(NOW.replace(tzinfo=zone) for zone in zones), NOW.isoformat(), None, long):
            with self.subTest(bad=bad):
                self.refused_empty(self.run_drill(now=bad), "time zone")

    def test_an_existing_receipt_that_cannot_be_read_is_left_as_it_is(self):
        good = json.dumps(RECEIPT).encode()
        cases = {"empty": b"", "not json": b"{", "extra key": json.dumps({**RECEIPT, "x": 1}).encode(),
                 "other group": json.dumps({**RECEIPT, "group": "R21"}).encode(),
                 "unknown kind": json.dumps({**RECEIPT, "kind": "real"}).encode(),
                 "over the cap": good + b" " * drill.RECEIPT_MAX_BYTES}
        for name, raw in cases.items():
            with self.subTest(name):
                self.left_as_it_is(raw)

    def test_the_newest_rehearsal_wins(self):
        self.run_drill()
        self.fill([*clean(), "{"])
        self.fails_with(lost=1, doubled=0)
        self.fill(clean())
        self.assertEqual(self.run_drill().receipt, RECEIPT)

    def test_a_disk_error_is_a_refusal_without_leftovers(self):
        with mock.patch.object(drill, "_mark", side_effect=OSError("full")):
            self.refused_after(self.run_drill(), "did not finish: OSError")
        with mock.patch.object(drill, "_mark", side_effect=ValueError("bad")):
            self.refused_after(self.run_drill(), "did not finish: ValueError")
        self.target.unlink()
        with mock.patch.object(drill, "_write", side_effect=OSError("full")):
            self.refused_empty(self.run_drill(), "receipt not written: OSError")
        with mock.patch.object(drill, "_write", side_effect=ValueError("bad")):
            self.refused_empty(self.run_drill(), "receipt not written: ValueError")
        self.live_receipt()
        real = os.lstat

        def no_access(path, **kw):
            if path == self.target:
                raise PermissionError(path)
            return real(path, **kw)
        with mock.patch.object(drill.os, "lstat", no_access):
            self.refused(self.run_drill(), "existing receipt is unreadable")
        self.assertEqual(self.on_disk()["kind"], "live")

    def test_passes_only_when_both_sides_worked_and_nothing_went_wrong(self):
        good = {"n6": 3, "conveyor": 3, "lost": 0, "doubled": 0}
        for over, passed in (({}, True), ({"n6": 0, "conveyor": 6}, False), ({"n6": 6, "conveyor": 0}, False),
                             ({"n6": 2, "lost": 1}, False), ({"n6": 2, "doubled": 1}, False)):
            with self.subTest(over), mock.patch.object(drill, "_play", return_value={**good, **over}):
                self.assertIs(self.run_drill().receipt["passed"], passed)

    def test_an_owner_nobody_knows_is_not_handled(self):
        self.assertEqual(drill._tally(["a", "b"], {"a": ["n6"], "b": ["someone"]}),
                         {"n6": 1, "conveyor": 0, "lost": 1, "doubled": 0})


class LockTests(Base):
    def setUp(self):
        super().setUp()
        self.lock = self.receipts / f"{GROUP}.lock"

    def left_over(self):
        self.lock.write_bytes(drill.LOCK_MARK)
        os.utime(self.lock, (1000, 1000))

    def run_at(self, clock):
        with mock.patch.object(drill, "time", clock):
            return self.run_drill()

    def test_a_taken_lock_is_waited_for_two_seconds_then_refused(self):
        self.left_over()
        clock = FakeTime(wall=1057.0)  # 59 s old when the wait ends
        self.refused(self.run_at(clock), "R19R20.lock is taken")
        self.assertTrue(2.0 <= clock.now < 2.2, clock.now)
        self.assertEqual(list(self.receipts.iterdir()), [self.lock])

    def test_a_lock_released_during_the_wait_is_taken(self):
        self.left_over()
        clock = FakeTime(on_sleep=lambda: self.lock.unlink(missing_ok=True))
        self.assertIsInstance(self.run_at(clock), drill.Drill)
        self.assertEqual(list(self.receipts.iterdir()), [self.target])

    def test_a_lock_that_vanishes_before_its_age_is_read_is_taken(self):
        real, tries = os.open, []

        def busy_once(path, *args, **kw):
            if path == self.lock and not tries:
                tries.append(path)
                raise FileExistsError(path)
            return real(path, *args, **kw)
        with mock.patch.object(drill.os, "open", busy_once):
            self.assertIsInstance(self.run_at(FakeTime()), drill.Drill)
        self.assertEqual(tries, [self.lock])

    def test_a_left_over_lock_is_taken_over(self):
        self.left_over()
        clock = FakeTime(wall=1061.0)
        self.assertIsInstance(self.run_at(clock), drill.Drill)
        self.assertEqual((clock.now, list(self.receipts.iterdir())), (0.0, [self.target]))

    def test_a_left_over_lock_that_cannot_be_read_once_is_waited_for(self):
        self.left_over()
        real, tries = drill._read, []

        def busy_once(path, cap):
            tries.append(path)
            return None if tries == [self.lock] else real(path, cap)
        clock = FakeTime(wall=1061.0)
        with mock.patch.object(drill, "_read", busy_once):
            self.assertIsInstance(self.run_at(clock), drill.Drill)
        self.assertEqual(clock.now, drill.LOCK_GAP_S)
        self.assertEqual(list(self.receipts.iterdir()), [self.target])

    def test_a_left_over_lock_that_another_run_moves_at_the_same_time_is_no_foreign_file(self):
        real_rename, real_read = os.rename, drill._read
        for name in ("moved on by the other run", "not readable for a moment"):
            with self.subTest(name):
                self.left_over()
                hit = []

                def rename(source, target):
                    real_rename(source, target)
                    if source == self.lock and not hit:
                        hit.append(target)
                        if name.startswith("moved"):  # Windows lets both renames succeed; the last one has it
                            os.unlink(target)

                def read(path, cap):
                    if hit == [path]:
                        hit.append(path)
                        return None
                    return real_read(path, cap)
                clock = FakeTime(wall=1061.0)
                with mock.patch.object(drill.os, "rename", rename), mock.patch.object(drill, "_read", read):
                    self.assertIsInstance(self.run_at(clock), drill.Drill)
                self.assertEqual(clock.now, drill.LOCK_GAP_S)
                self.assertEqual(list(self.receipts.iterdir()), [self.target])

    def test_a_lock_is_taken_over_only_once(self):
        self.left_over()
        real, calls = os.unlink, []

        def another_dead_writer(path, **kw):
            calls.append(path)
            self.assertLess(len(calls), 5)
            real(path, **kw)
            self.left_over()
        with mock.patch.object(drill.os, "unlink", another_dead_writer):
            self.refused(self.run_at(FakeTime(wall=1061.0)), "is taken")
        self.assertEqual([path.name.rpartition(".")[0] for path in calls], [self.lock.name])  # moved aside first
        self.assertEqual(list(self.receipts.iterdir()), [self.lock])

    def test_a_held_lock_is_not_taken_over_however_old(self):
        handle = drill._make_lock(self.lock)
        try:
            self.assertEqual(self.lock.read_bytes(), drill.LOCK_MARK)
            os.utime(self.lock, (1000, 1000))
            self.refused(self.run_at(FakeTime(wall=5000.0)), "is taken")
        finally:
            os.close(handle)
        self.assertEqual(list(self.receipts.iterdir()), [self.lock])

    def test_a_lock_that_cannot_be_created_is_refused(self):
        self.lock.mkdir()
        self.refused(self.run_at(FakeTime()), "cannot be created")
        with mock.patch.object(drill, "_take_lock", side_effect=OSError("full")):
            self.refused(self.run_drill(), "receipt not written: OSError")

    def test_the_lock_is_gone_after_a_refusal_and_after_an_error(self):
        self.live_receipt()
        self.refused(self.run_drill(), "does not replace a live receipt")
        self.assertEqual(list(self.receipts.iterdir()), [self.target])
        self.target.unlink()
        with mock.patch.object(drill, "_write", side_effect=RuntimeError("bug")):
            self.assertRaises(RuntimeError, self.run_drill)
        self.assertEqual(list(self.receipts.iterdir()), [])

    def test_neg_inbox_that_is_the_lock_or_the_receipt_is_refused_unchanged(self):
        good = self.inbox.read_bytes()
        for path in (self.lock, self.target):
            spellings = {"same": path, "text": str(path), "dots": self.root / ".." / "drills" / path.name,
                         "hard link": self.top / "linked.jsonl"}
            for name, inbox in spellings.items():
                path.write_bytes(good)
                if name == "hard link":
                    os.link(path, inbox)
                os.utime(path, (1000, 1000))
                with self.subTest(path.name, name=name):
                    self.refused(self.run_drill(inbox=inbox), "own lock or receipt")
                    self.assertEqual(path.read_bytes(), good)
                    self.assertEqual(list(self.receipts.iterdir()), [path])
            path.unlink()
            (self.top / "linked.jsonl").unlink()

    def test_neg_inbox_that_cannot_be_compared_is_refused(self):
        real = os.stat
        for name in (f"{GROUP}.lock", f"{GROUP}.json"):
            def stat(path, *args, name=name, **kwargs):
                if os.path.basename(str(path)) == name:
                    raise PermissionError("no")
                return real(path, *args, **kwargs)
            with self.subTest(name), mock.patch.object(drill.os, "stat", stat):
                self.refused_empty(self.run_drill(), "cannot be told apart")

    def test_an_inbox_beside_the_receipt_is_fine(self):
        beside = self.receipts / "R21.lock"  # another group's name: this drill never touches it
        beside.write_bytes(self.inbox.read_bytes())
        self.assertTrue(self.run_drill(inbox=beside).receipt["passed"])
        self.assertTrue(beside.exists())

    def test_a_lock_that_cannot_be_removed_does_not_hide_a_written_receipt(self):
        real = os.unlink

        def scanned(path, *args, **kw):
            if path == self.lock:
                raise PermissionError("scanned")
            real(path, *args, **kw)
        with mock.patch.object(drill.os, "unlink", scanned):
            self.assertTrue(self.run_drill().receipt["passed"])
        self.assertEqual(self.on_disk(), RECEIPT)
        self.assertTrue(self.lock.exists())

    def test_a_write_that_raises_after_it_replaced_is_refused_and_stays_safe(self):
        real = drill._write

        def writes_then_raises(*args):
            real(*args)
            raise OSError("late")
        with mock.patch.object(drill, "_write", writes_then_raises):
            self.refused_after(self.run_drill(), "receipt not written: OSError")


class DoubtfulInboxTests(Base):
    """N6GROUPDRILL2FIX2: one line that is no whole event stops the drill; the inbox is one open file."""
    ESCAPED_QUOTE = '{"prefix\\"event_id":"e0"}'  # the key is prefix"event_id

    def nothing_replayed(self, lines, first, lost=1, end="\n"):
        judged = []
        self.inbox.write_bytes(("\n".join(lines) + end).encode("utf-8", "surrogateescape"))
        judge = {PORT: lambda given: judged.append(given) or ("agree", "")}
        with mock.patch.dict(drill._ADAPTERS, {GROUP: judge}):
            result = self.fails_with(lost=lost, doubled=0)
        self.assertEqual((result.n6, result.conveyor, judged), (0, 0, []))
        self.assertEqual(result.reason, f"unreadable line {first}")

    def test_neg_escaped_quote_in_another_key_stops_the_drill(self):
        line = self.ESCAPED_QUOTE
        self.assertEqual(json.loads(line), {'prefix"event_id': "e0"})
        self.nothing_replayed([*clean(), line], first=7)
        self.nothing_replayed([line, *clean()], first=1)

    def test_neg_two_unreadable_lines_that_name_one_id_are_two(self):
        self.nothing_replayed([*clean(), self.ESCAPED_QUOTE, self.ESCAPED_QUOTE], first=7, lost=2)
        self.nothing_replayed([*clean(), *['{"event_id": "e0", "inp'] * 3], first=7, lost=3)

    def test_neg_last_line_without_its_end_is_unreadable(self):
        self.nothing_replayed(clean(), first=6, end="")
        self.nothing_replayed([*clean(), event("e6")[:-9]], first=7, end="")

    def test_neg_line_that_is_not_utf8_is_unreadable(self):
        self.assertTrue(self.run_drill().receipt["passed"])  # the older pass must not outlive the failed drill
        self.nothing_replayed(["\udcff" + event("e0"), *clean()[1:]], first=1)  # the byte ff
        self.nothing_replayed([*clean(), '{"event_id": "e\udcc3'], first=7, end="")  # cut inside a character
        self.nothing_replayed([*clean(), "\udcff", "\udcff"], first=7, lost=2)

    def test_neg_event_with_a_blank_origin_is_unreadable(self):
        for origin in ("", " \t"):
            with self.subTest(origin=origin):
                line = json.dumps({**json.loads(event("e6")), "origin": origin})
                self.nothing_replayed([*clean(), line], first=7)

    def test_neg_a_doubtful_inbox_with_few_events_has_a_receipt_too(self):
        self.nothing_replayed(["{"], first=1)
        self.nothing_replayed([*clean(2), "{", "[]"], first=3, lost=2)

    def test_blank_lines_count_for_the_line_number(self):
        self.nothing_replayed(["", " \t\r", *clean(), "", "{", "", "{"], first=1, lost=6)

    def test_neg_line_the_readers_may_split_otherwise_is_unreadable(self):
        row = event("e6")
        odd = {"CR between tokens": row.replace(": ", ":\r", 1), "CR CR LF": row + "\r\r",
               "CR before": "\r" + row, "tab between tokens": row.replace(": ", ":\t", 1),
               "BOM": "\ufeff" + row, "blank": "", "blank CRLF": "\r", "spaces": "  ", "tab": "\t",
               **{f"U+{ord(c):04X} in a text": row.replace("live", f"li{c}ve")
                  for c in "\u2028\u2029\x85\xa0\xe9\x00\x0b\x0c\x1c\x1d\x1e\x7f\udcff"}}
        for name, line in odd.items():
            for at in (0, 3, 6):
                with self.subTest(name, at=at):
                    self.nothing_replayed([*clean()[:at], line, *clean()[at:]], first=at + 1)

    def test_neg_only_printable_ascii_may_stand_in_a_line(self):
        head, tail = event("e0").encode().split(b"live")
        passed = [byte for byte in range(256)
                  if drill._bad_lines(head + b"li" + bytes([byte]) + b"ve" + tail + b"\n", GROUP) == (0, 0)]
        self.assertEqual(passed, [byte for byte in range(0x20, 0x7F) if byte not in b'"\\'])

    def test_neg_a_tail_without_its_line_end_is_unreadable(self):
        for tail in (" \t", " ", "\t", "\r", "\x00", "\x1a", "\ufeff"):
            with self.subTest(tail=tail):
                self.nothing_replayed([*clean(), tail], first=7, end="")

    def test_neg_an_inbox_in_another_encoding_is_unreadable(self):
        text = "\n".join(clean()) + "\n"
        for name in ("utf-16", "utf-16-le", "utf-32-le"):
            with self.subTest(name):
                raw = text.encode(name).decode("utf-8", "surrogateescape")
                self.nothing_replayed([raw], first=1, lost=7, end="")

    def test_crlf_and_mixed_line_ends_pass(self):
        for ends in (("\r\n",) * 6, ("\r\n", "\n") * 3):
            self.inbox.write_bytes("".join(map("".join, zip(clean(), ends, strict=True))).encode())
            with self.subTest(ends=ends):
                self.assertEqual(self.run_drill().receipt, RECEIPT)

    def test_neg_a_reader_that_gives_other_rows_than_there_are_lines_is_a_refusal(self):
        real = drill._jsonl
        for name, reader, count in (("drops", lambda path: real(path)[1:], 5),
                                    ("doubles", lambda path: real(path) + real(path)[:1], 7),
                                    ("cannot read", lambda path: [], 0)):
            with self.subTest(name), mock.patch.object(drill, "_jsonl", reader):
                self.refused_after(self.run_drill(), f"N6 reads {count} rows from 6 lines")

    def test_neg_a_second_rehearsal_is_refused_from_before_the_inbox_is_opened(self):
        real, lock, inner = drill._hold, self.receipts / f"{GROUP}.lock", []

        def held(*args):
            if not inner:
                inner.append(lock.exists())
                inner.append(self.run_drill())
            return real(*args)
        with mock.patch.object(drill, "_hold", held), mock.patch.object(drill, "time", FakeTime()):
            self.assertEqual(self.run_drill().receipt, RECEIPT)
        self.assertIs(inner[0], True)
        self.refused(inner[1], "is taken")
        self.assertEqual(list(self.receipts.iterdir()), [self.target])

    def test_neg_an_inbox_replaced_while_waiting_for_the_lock_is_refused(self):
        real = drill._take_lock

        def replaced(*args):
            other = self.top / "other.jsonl"
            other.write_bytes(self.inbox.read_bytes())
            os.replace(other, self.inbox)
            return real(*args)
        with mock.patch.object(drill, "_take_lock", replaced):
            self.refused_after(self.run_drill(), "not a readable plain file")

    def test_neg_link_above_the_inbox_that_goes_away_does_not_free_the_file(self):
        real, good = drill._own_file, self.inbox.read_bytes()
        for name in (f"{GROUP}.lock", f"{GROUP}.json"):
            path, above = self.receipts / name, self.top / "above"
            path.write_bytes(good)
            os.utime(path, (1000, 1000))
            self.link(above, self.receipts)

            def own(*args, _above=above):
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(_above)
                return real(*args)
            with self.subTest(name), mock.patch.object(drill, "_own_file", own):
                self.refused(self.run_drill(inbox=above / name), "own lock or receipt")
                self.assertFalse(os.path.lexists(above))
                self.assertEqual(path.read_bytes(), good)
            path.unlink(missing_ok=True)

    def test_neg_lock_that_became_the_inbox_is_not_taken_over(self):
        take, unlink, rename = drill._take_lock, os.unlink, os.rename
        good, lock, gone = self.inbox.read_bytes(), self.receipts / f"{GROUP}.lock", []

        def linked(*args):  # after the first check, before the lock is taken
            os.link(self.inbox, lock)
            os.utime(lock, (1000, 1000))
            return take(*args)

        def spy(path, *args, **kw):
            gone.append(Path(path))
            return unlink(path, *args, **kw)

        def moved(path, *args, **kw):
            gone.append(Path(path))
            return rename(path, *args, **kw)
        with mock.patch.object(drill, "_take_lock", linked), mock.patch.object(drill.os, "unlink", spy), \
                mock.patch.object(drill.os, "rename", moved):
            self.refused(self.run_drill(), "is the inbox")
        self.assertNotIn(lock, gone)  # neither deleted nor moved, not even for a moment
        self.assertEqual((self.inbox.read_bytes(), lock.read_bytes()), (good, good))
        self.assertFalse(self.target.exists())

    def test_neg_inbox_renamed_to_a_left_over_lock_after_its_check_is_not_deleted(self):
        good, lock = self.inbox.read_bytes(), self.receipts / f"{GROUP}.lock"
        lock.write_bytes(drill.LOCK_MARK)
        os.utime(self.inbox, (1000, 1000))
        os.utime(lock, (1000, 1000))

        def after_a_swap(call):
            def swapped(path, *args, **kw):
                if Path(path) == lock and self.inbox.exists():
                    os.replace(self.inbox, lock)
                return call(path, *args, **kw)
            return swapped
        with mock.patch.object(drill.os, "unlink", after_a_swap(os.unlink)), \
                mock.patch.object(drill.os, "rename", after_a_swap(os.rename)):
            self.refused(self.run_drill(), "is the inbox")
        self.assertFalse(self.inbox.exists())
        self.assertEqual([*self.receipts.iterdir()], [lock])
        self.assertEqual(lock.read_bytes(), good)

    def foreign_kept(self, theirs: bytes) -> None:
        """The run refuses, and the file at the lock's name is still the only one there, byte for byte."""
        self.refused(self.run_drill(), "is taken")
        self.assertEqual([*self.receipts.iterdir()], [self.receipts / f"{GROUP}.lock"])
        self.assertEqual((self.receipts / f"{GROUP}.lock").read_bytes(), theirs)

    def test_foreign_inbox_at_lock_name_is_kept(self):
        lock, theirs, moved = self.receipts / f"{GROUP}.lock", self.inbox.read_bytes(), []
        rename = os.rename

        def spy(path, *args, **kw):
            moved.append(Path(path))
            return rename(path, *args, **kw)
        mark = drill.LOCK_MARK  # a whole inbox of another run, one byte of it, none yet, and near misses of a lock
        for data in (theirs, b"{", b"", mark[:-1], mark + b"\n", mark.upper()):
            lock.write_bytes(data)
            os.utime(lock, (1000, 1000))
            with self.subTest(size=len(data)), mock.patch.object(drill.os, "rename", spy), \
                    mock.patch.object(drill, "time", FakeTime(wall=5000.0)):
                self.foreign_kept(data)
                self.assertEqual(moved, [])  # not moved either, not even for a moment
        self.assertEqual(self.inbox.read_bytes(), theirs)

    def test_neg_foreign_inbox_renamed_to_a_left_over_lock_after_its_check_is_kept(self):
        lock, other, rename = self.receipts / f"{GROUP}.lock", self.top / "other.jsonl", os.rename
        theirs = self.inbox.read_bytes()
        other.write_bytes(theirs)
        lock.write_bytes(drill.LOCK_MARK)
        os.utime(lock, (1000, 1000))

        def swapped(path, *args, **kw):  # right after the lock was judged to be left over
            if Path(path) == lock and other.exists():
                os.replace(other, lock)
            return rename(path, *args, **kw)
        with mock.patch.object(drill.os, "rename", swapped):
            self.foreign_kept(theirs)
        self.assertFalse(other.exists())

    def test_neg_empty_foreign_inbox_renamed_to_a_left_over_lock_after_its_check_is_kept(self):
        self.displaced(b"", lambda lock: None)
        self.assertEqual([*self.receipts.iterdir()], [self.receipts / f"{GROUP}.lock"])
        self.assertEqual((self.receipts / f"{GROUP}.lock").read_bytes(), b"")

    def displaced(self, theirs, then):
        """A run whose stale lock is swapped for another run's inbox right before the rename; ``then`` runs
        right after it. Its refusal."""
        lock, other, rename = self.receipts / f"{GROUP}.lock", self.top / "other.jsonl", os.rename
        other.write_bytes(theirs)
        lock.write_bytes(drill.LOCK_MARK)
        os.utime(lock, (1000, 1000))

        def swapped(path, *args, **kw):
            late = Path(path) == lock and other.exists()
            if late:
                os.replace(other, lock)
            rename(path, *args, **kw)
            if late:
                then(lock)
        with mock.patch.object(drill.os, "rename", swapped):
            result = self.run_drill()
        self.assertFalse(other.exists())
        self.assertIsInstance(result, drill.Refused)
        return result

    def kept_aside(self, result, theirs):
        """The one file beside the lock holds ``theirs`` and the refusal names it."""
        aside, = (path for path in self.receipts.iterdir() if path.name != f"{GROUP}.lock")
        self.assertEqual(aside.read_bytes(), theirs)
        self.assertIn(aside.name, result.reason)

    def test_neg_a_displaced_inbox_never_replaces_a_new_lock(self):
        theirs = self.inbox.read_bytes()
        result = self.displaced(theirs, lambda lock: lock.write_bytes(b"new lock"))
        self.assertEqual((self.receipts / f"{GROUP}.lock").read_bytes(), b"new lock")
        self.kept_aside(result, theirs)

    def test_neg_a_displaced_inbox_that_cannot_be_put_back_is_named(self):
        theirs = self.inbox.read_bytes()
        with mock.patch.object(drill.os, "link", side_effect=OSError("no hard links here")):
            result = self.displaced(theirs, lambda lock: None)
        self.assertFalse((self.receipts / f"{GROUP}.lock").exists())
        self.kept_aside(result, theirs)

    def test_neg_a_displaced_folder_is_named(self):
        def folder(lock):
            aside, = self.receipts.iterdir()
            aside.unlink()
            aside.mkdir()
        result = self.displaced(b"{", folder)
        aside, = self.receipts.iterdir()
        self.assertTrue(aside.is_dir())
        self.assertIn(aside.name, result.reason)

    def test_neg_a_lock_that_cannot_be_marked_is_removed(self):
        for error in ({"side_effect": OSError("full")}, {"return_value": 3}):
            with self.subTest(error), mock.patch.object(drill.os, "write", **error):
                self.refused_empty(self.run_drill(), "receipt not written: OSError")

    def test_neg_empty_own_inbox_at_the_lock_name_is_kept(self):
        # it holds nothing that could tell it from another file, so its identity is looked at as well
        for late in (False, True):
            lock, take, rename = self.receipts / f"{GROUP}.lock", drill._take_lock, os.rename
            self.inbox.write_bytes(b"")
            moved = []
            if late:
                lock.write_bytes(drill.LOCK_MARK)
                os.utime(lock, (1000, 1000))

            def linked(*args, _lock=lock, _late=late, _take=take):
                if not _late:
                    os.link(self.inbox, _lock)
                    os.utime(_lock, (1000, 1000))
                return _take(*args)

            def swapped(path, *args, _lock=lock, _late=late, _rename=rename, _moved=moved, **kw):
                _moved.append(Path(path) == _lock)
                if _late and Path(path) == _lock and self.inbox.exists():
                    os.replace(self.inbox, _lock)
                return _rename(path, *args, **kw)
            with self.subTest(late=late), mock.patch.object(drill, "_take_lock", linked), \
                    mock.patch.object(drill.os, "rename", swapped):
                self.foreign_kept(b"")
                self.assertEqual(any(moved), late)  # known before the rename: never moved, not even for a moment
            lock.unlink()

    def test_an_event_that_arrives_after_the_read_is_not_part_of_the_drill(self):
        alone, bad_lines = self.run_drill(), drill._bad_lines
        late = {**json.loads(clean()[0]), "event_id": "late"}

        def arrives(*args):  # the inbox has been read, its rows have not
            with open(self.inbox, "ab") as inbox:
                inbox.write(json.dumps(late).encode("ascii") + b"\n")
            return bad_lines(*args)
        with mock.patch.object(drill, "_bad_lines", arrives):
            self.assertEqual(self.run_drill(), alone)
        self.assertIn(b'"late"', self.inbox.read_bytes())

    def test_neg_without_a_root_nothing_is_read_and_nothing_written(self):
        self.assertTrue(self.run_drill().receipt["passed"])
        older = self.target.read_bytes()
        self.fill([*clean(), "{"])
        with self.inbox_handles() as opened:
            self.refused(self.run_drill(root=self.root / "gone"), "root is not a plain folder")
        self.assertEqual((opened, self.target.read_bytes()), ([], older))

    def test_neg_receipt_that_became_the_inbox_is_not_replaced(self):
        old_receipt, write, looked, wrote = drill._old_receipt, drill._write, [], []

        def linked(*args):
            receipt = old_receipt(*args)
            looked.append(args)
            if len(looked) == at:
                self.target.unlink(missing_ok=True)
                os.link(self.inbox, self.target)
            return receipt

        def written(*args):
            wrote.append(args)
            write(*args)
        for at in (1, 2):  # before the retraction, before the result
            for lines in (clean(), [*clean(), "{"]):
                with self.subTest(at=at, lines=len(lines)):
                    self.target.unlink(missing_ok=True)
                    looked.clear()
                    wrote.clear()
                    self.fill(lines)
                    good = self.inbox.read_bytes()
                    with mock.patch.object(drill, "_old_receipt", linked), \
                            mock.patch.object(drill, "_write", written):
                        self.refused(self.run_drill(), "the receipt is the inbox now")
                    self.assertEqual((len(wrote), self.inbox.read_bytes(), self.target.read_bytes()),
                                     (at - 1, good, good))

    def test_the_inbox_stays_open_until_the_receipt_is_written(self):
        write, still_open = drill._write, []

        def written(*args):
            still_open.append((os.path.samestat(os.fstat(opened[-1]), os.stat(self.inbox)),
                               os.lseek(opened[-1], 0, os.SEEK_CUR) > 0))
            return write(*args)
        with self.inbox_handles() as opened, mock.patch.object(drill, "_write", written):
            # (open, read): the first write is the retraction, the inbox is open then but not read yet.
            first, last = (True, False), (True, True)
            for lines, over, writes, opens in ((clean(), {}, [first, last], 2),
                                               ([*clean(), "{"], {}, [first, last], 2),
                                               (clean(2), {}, [first], 2),
                                               (clean(), {"root": self.top / "none"}, [], 0),
                                               (clean(), {"now": None}, [], 1)):
                with self.subTest(lines=len(lines), over=over):
                    opened.clear()
                    still_open.clear()
                    self.fill(lines)
                    self.run_drill(**over)
                    self.assertEqual((still_open, len(opened)), (writes, opens))
                    for handle in opened:
                        self.assertRaises(OSError, os.fstat, handle)

    def test_neg_inbox_that_fails_to_close_does_not_raise(self):
        write = drill._write

        def closes_early(*args):
            write(*args)
            if len(opened) == 2:  # not at the retraction
                os.close(opened[1])  # the drill's own close fails now
        with self.inbox_handles() as opened, mock.patch.object(drill, "_write", closes_early):
            self.assertTrue(self.run_drill().receipt["passed"])
        self.assertTrue(self.on_disk()["passed"])

    def test_neg_inbox_that_cannot_be_read_after_its_open_leaves_no_handle(self):
        real = os.fdopen

        def no_memory(handle, *args, **kw):
            if handle in opened:
                raise OSError("no memory")
            return real(handle, *args, **kw)
        with self.inbox_handles() as opened, mock.patch.object(drill.os, "fdopen", no_memory):
            self.refused_after(self.run_drill(), "not a readable plain file")
        self.assertRaises(OSError, os.fstat, opened[0])


class RetractionTests(Base):
    """An older pass stops counting before anything is measured, so no failed result can hide behind it."""
    TORN = [*clean(), "{"]

    def setUp(self):
        super().setUp()
        self.assertTrue(self.run_drill().receipt["passed"])
        self.older = self.target.read_bytes()

    def unchanged(self, result, why):
        self.refused(result, why)
        self.assertEqual(list(self.receipts.iterdir()), [self.target])
        self.assertEqual(self.target.read_bytes(), self.older)

    @contextlib.contextmanager
    def reads(self):
        real, paths = drill._hold, []  # the only code that reads the inbox
        with mock.patch.object(drill, "_hold", lambda path, *args: paths.append(path) or real(path, *args)):
            yield paths

    def test_neg_inbox_cannot_be_renamed_onto_the_receipt_while_that_is_replaced(self):
        write, good, blocked = drill._write, self.inbox.read_bytes(), []

        def renamed_first(*args):
            try:
                os.replace(self.inbox, self.target)
            except PermissionError:
                blocked.append(True)
            return write(*args)
        if os.name == "nt":  # elsewhere an open file can be renamed
            with mock.patch.object(drill, "_write", renamed_first):
                self.assertTrue(self.run_drill().receipt["passed"])
            self.assertEqual((blocked, self.inbox.read_bytes()), ([True, True], good))

    def test_neg_receipt_held_open_for_the_whole_run_means_nothing_is_measured(self):
        self.fill(self.TORN)
        with self.reads() as read, open(self.target, "rb"):
            result = self.run_drill()
        if os.name == "nt":
            self.unchanged(result, "receipt not written: PermissionError")
            self.assertNotIn(self.inbox, read)
        else:  # an open file can be replaced
            self.assertFalse(self.on_disk()["passed"])

    def test_neg_receipt_held_open_after_the_retraction_does_not_pass(self):
        real = drill._hold

        def hold(path, *args):
            if path == self.inbox:
                held.enter_context(open(self.target, "rb"))
            return real(path, *args)
        for lines in (self.TORN, clean()):
            with self.subTest(lines=len(lines)):
                self.target.write_bytes(self.older)
                self.assertEqual(self.gate_says()[0], gate.READY)
                self.fill(lines)
                with contextlib.ExitStack() as held, mock.patch.object(drill, "_hold", hold):
                    result = self.run_drill()
                if os.name == "nt":
                    self.refused_after(result, "receipt not written: PermissionError")
                    self.assertEqual(self.gate_says()[0], gate.NOT_READY)
                else:  # an open file can be replaced
                    self.assertEqual(self.on_disk()["passed"], lines != self.TORN)

    def test_neg_drill_that_is_interrupted_does_not_leave_the_older_pass(self):
        with mock.patch.object(drill, "_conveyor_run", side_effect=KeyboardInterrupt):
            self.assertRaises(KeyboardInterrupt, self.run_drill)
        self.assertEqual([*self.root.iterdir(), *self.receipts.iterdir()], [self.target])
        self.assertEqual(self.on_disk(), {**RECEIPT, "passed": False})

    def test_neg_too_few_events_do_not_leave_the_older_pass(self):
        self.fill(clean(2))
        self.refused_after(self.run_drill(), "needs 3")
        self.assertEqual(self.gate_says()[0], gate.NOT_READY)

    def test_neg_rehearsal_leaves_an_older_live_receipt_and_reads_nothing(self):
        self.older = self.live_receipt()
        self.fill(self.TORN)
        with self.reads() as read:
            self.unchanged(self.run_drill(), "does not replace a live receipt (this one: not run)")
        self.assertNotIn(self.inbox, read)

    def test_neg_receipt_planted_during_the_replay(self):
        real = drill._play

        def planted(*args):
            counts = real(*args)
            self.target.write_bytes(self.older)
            return counts
        self.fill([*clean()[:-1], event("e5", UNKNOWN)])
        with mock.patch.object(drill, "_play", planted):
            self.fails_with(lost=1, doubled=0)  # a planted pass does not outlive the result
            self.older = json.dumps({**RECEIPT, "kind": "live"}).encode("ascii")
            self.target.write_bytes(json.dumps(RECEIPT).encode("ascii"))
            self.unchanged(self.run_drill(), "does not replace a live receipt (this one: {")


class ReviewFindingTests(Base):
    """N6GROUPDRILL2FIX5: only rehearsals are written, only a plain file is a left-over lock, bad lines are
    counted and not listed."""
    def setUp(self):
        super().setUp()
        self.lock = self.receipts / f"{GROUP}.lock"

    def test_neg_the_tool_has_no_way_to_write_a_live_receipt(self):
        source = (ROOT / "scripts" / "n6_group_drill.py").read_text("utf-8")
        for name in ("begin_live", "record_live", "approval"):
            self.assertNotIn(name, source)
        self.assertEqual([name for name in vars(drill) if "live" in name.lower()], [])
        self.assertEqual(list(drill.Drill.__dataclass_fields__), ["receipt", "n6", "conveyor", "reason"])

    def test_neg_an_old_pass_with_a_loss_is_unreadable(self):
        for kind in drill.KINDS:
            for over in ({"lost": 1}, {"doubled": 1}, {"lost": 10 ** 9, "doubled": 10 ** 9}):
                with self.subTest(kind, over=over):
                    self.left_as_it_is(json.dumps({**RECEIPT, "kind": kind, **over}).encode("ascii"))

    def not_taken_over(self):
        seen = os.lstat(self.lock)
        with mock.patch.object(drill, "time", FakeTime(wall=seen.st_mtime + 61)):
            self.refused(self.run_drill(), "is taken")
        self.assertEqual(list(self.receipts.iterdir()), [self.lock])  # no receipt, nothing moved aside
        self.assertTrue(os.path.samestat(os.lstat(self.lock), seen))

    def test_neg_an_old_folder_with_the_locks_name_is_left_alone(self):
        self.lock.mkdir()
        self.not_taken_over()
        (self.lock / "theirs").write_bytes(b"theirs")
        self.not_taken_over()
        self.assertEqual((self.lock / "theirs").read_bytes(), b"theirs")

    def test_neg_an_old_link_with_the_locks_name_is_left_alone(self):
        there = self.top / "there"
        there.mkdir()
        (there / "theirs").write_bytes(b"theirs")
        self.link(self.lock, there)
        self.addCleanup(os.unlink, self.lock)
        self.not_taken_over()
        self.assertEqual((there / "theirs").read_bytes(), b"theirs")

    def file_link(self, to):
        try:
            os.symlink(to, self.lock)  # a junction cannot lead to a file
        except OSError as error:
            self.skipTest(f"no right to make a symlink: {error}")

    def test_neg_an_old_link_to_a_plain_file_is_left_alone(self):
        there = self.top / "there"
        there.write_bytes(b"theirs")
        self.file_link(there)
        self.not_taken_over()
        self.assertEqual(there.read_bytes(), b"theirs")

    def test_neg_a_link_that_leads_nowhere_is_left_alone(self):
        nowhere = self.top / "nowhere"
        self.file_link(nowhere)
        self.not_taken_over()
        self.assertFalse(nowhere.exists())  # nor is a file made where the link leads

    def test_neg_bad_lines_are_counted_without_a_list_of_them(self):
        size = 2 ** 18
        good = (event("e0") + "\n").encode("ascii")
        for raw, expected in ((b"\n" * size, (1, size)), (good + b"\n" * size, (2, size)),
                              (b"\n" * size + b"{", (1, size + 1)), (good, (0, 0)), (b"", (0, 0))):
            tracemalloc.start()
            try:
                self.assertEqual(drill._bad_lines(raw, GROUP), expected)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertLess(peak, size)  # one list entry for each line would be many times this
        self.inbox.write_bytes(b"\n" * 1000)
        self.assertEqual(self.fails_with(lost=1000, doubled=0).reason, "unreadable line 1")


class PortsAndReaderTests(Base):
    """What main changed after the drill was written: two ports for one group, a reader that judges less."""

    def both(self, eid, **inputs):
        return json.dumps({"event_id": eid, "origin": "live", "inputs": inputs})

    def reader_run(self, lines, lost):
        self.fill(lines)
        result = self.run_drill("R26")
        self.assertIsInstance(result, drill.Drill)
        self.assertEqual(self.on_disk("R26"), {**RECEIPT, "group": "R26", "passed": lost == 0, "lost": lost})
        return result

    def test_a_group_with_two_ports_counts_events_of_both(self):
        self.fill([event(f"{port}{number}", AGREE, port) for number in range(3)
                   for port in ("ffrehearse", "ffpush")])
        result = self.run_drill()
        self.assertEqual((result.receipt, result.n6 + result.conveyor), (RECEIPT, 6))
        for port in ("ffrehearse", "ffpush"):
            with self.subTest(port):
                self.fill([*clean(), event("bad", UNKNOWN, port)])
                self.fails_with(lost=1, doubled=0)

    def test_an_event_with_both_ports_needs_both_decisions(self):
        self.fill([self.both(f"b{number}", ffrehearse=AGREE, ffpush=AGREE) for number in range(4)])
        result = self.run_drill()
        self.assertEqual((result.receipt, result.n6 + result.conveyor), (RECEIPT, 4))
        for name, inputs in {"push undecided": {"ffrehearse": AGREE, "ffpush": UNKNOWN},
                             "rehearsal undecided": {"ffrehearse": UNKNOWN, "ffpush": AGREE},
                             "push null": {"ffrehearse": AGREE, "ffpush": None},
                             "rehearsal null": {"ffrehearse": None, "ffpush": AGREE}}.items():
            with self.subTest(name):
                self.fill([*clean(), self.both("bad", **inputs)])
                self.fails_with(lost=1, doubled=0)

    def test_neg_an_event_without_a_port_of_the_group_is_not_decided(self):
        self.assertTrue(drill._decided(GROUP, event("e0")))
        self.assertFalse(drill._decided(GROUP, event("e0", BLOCKED, "reader")))

    def test_reader_event_that_is_not_judged_is_left_out_and_named(self):
        judged = clean(4, BLOCKED, "reader")
        self.assertIsNone(self.reader_run(judged, lost=0).reason)
        lines = [event("p0", PASSED, "reader"), *judged, event("p1", PASSED, "reader")]
        result = self.reader_run(lines, lost=0)
        self.assertEqual(result.n6 + result.conveyor, 4)
        self.assertEqual(result.reason, "2 events left out: the reader does not judge their status")

    def test_neg_left_out_events_do_not_count_as_enough(self):
        self.fill([*clean(2, BLOCKED, "reader"), *(event(f"p{n}", PASSED, "reader") for n in range(5))])
        self.refused(self.run_drill("R26"), "2 events for R26, needs 3; 5 events left out")
        self.assertIs(self.on_disk("R26")["passed"], False)

    def test_neg_malformed_reader_event_is_lost(self):
        for name, given in {"extra field": {**PASSED, "more": 1}, "unknown kind": {**PASSED, "kind": "nosuch"},
                            "status no word": {**PASSED, "status": "not a word"}, "null": None,
                            "status missing": {"report": "S1", "kind": "pass"},
                            "judged status": {**BLOCKED, "more": 1}}.items():
            with self.subTest(name):
                lines = [*clean(4, BLOCKED, "reader"), event("bad", given, "reader")]
                self.assertIsNone(self.reader_run(lines, lost=1).reason)

    def test_neg_one_id_with_a_second_content_is_lost_and_not_left_out(self):
        for name, second in {"judged": BLOCKED, "not judged": {**PASSED, "report": "S2"}}.items():
            with self.subTest(name):
                twice = [event("two", given, "reader") for given in (PASSED, second)]
                self.assertIsNone(self.reader_run([*clean(4, BLOCKED, "reader"), *twice], lost=1).reason)

    def test_neg_none_of_another_group_stays_lost(self):
        for name, line in {"alone": event("bad", UNKNOWN),
                           "with a reader input": self.both("bad", ffrehearse=UNKNOWN, reader=PASSED)}.items():
            with self.subTest(name):
                self.fill([*clean(), line])
                self.assertIsNone(self.fails_with(lost=1, doubled=0).reason)


def ci(result="success", checks=False, required=True, **over):
    """One ci_watch input in the form scripts/n6_shadow_run.py writes; ``checks``/``required``: is the key there."""
    ledger = {"event": "ci_result", "lane": "L1", "sha": SHA, "result": result}
    green = result == "success"
    finish = {"event": "finish", "lane": "L1", "status": "GREEN" if green else "BLOCKED",
              "reason": None if green else "CI: https://example.invalid/1 failure"}
    given = {"sha": SHA, "finish": finish, "events": json.dumps(ledger) + "\n"}
    if required:
        given["required"] = ["unit"]
    if checks:
        given["checks"] = json.dumps({"total_count": 1, "check_runs": [
            {"name": "unit", "head_sha": SHA, "status": "completed", "conclusion": result}]})
    return {**given, **over}


class OldCiEventTests(Base):
    """N6DRILLLEFT1: ci_watch events from before the writers stored what the adapter needs."""
    CI = "R17R18"

    def ci_event(self, eid, *args, **kwargs):
        return event(eid, ci(*args, **kwargs), "ci_watch")

    def judged(self):
        """Six decided events; the first one with "checks" is the first of them."""
        return [self.ci_event(f"new{number}", checks=True) for number in range(6)]

    def ci_run(self, lines, lost, played):
        self.fill(lines)
        result = self.run_drill(self.CI)
        self.assertIsInstance(result, drill.Drill)
        self.assertEqual(self.on_disk(self.CI), {**RECEIPT, "group": self.CI, "passed": lost == 0, "lost": lost})
        self.assertEqual((result.receipt, result.n6 + result.conveyor), (self.on_disk(self.CI), played))
        return result.reason

    def test_old_ci_event_without_required_is_left_out_by_name(self):
        old = [self.ci_event("a0", required=False), self.ci_event("a1", "failure", required=False),
               self.ci_event("a0#required", "failure")]
        self.assertEqual(self.ci_run([*old, *self.judged()], lost=0, played=7),
                         "2 old CI events without a required list and 0 old green CI events without checks left out")

    def test_old_green_ci_event_without_checks_is_left_out_by_name(self):
        old = [self.ci_event(f"b{number}") for number in range(3)]
        lines = [*old, self.ci_event("a0", required=False), *self.judged()]
        self.assertEqual(self.ci_run(lines, lost=0, played=6),
                         "1 old CI events without a required list and 3 old green CI events without checks left out")
        self.assertIsNone(self.ci_run(self.judged(), lost=0, played=6))

    def still_lost(self, cases):
        """Each input is old and lacks a field, and the one old event beside it is left out alone."""
        for name, given in cases.items():
            with self.subTest(name):
                lines = [event("bad", given, "ci_watch"), self.ci_event("b0"), *self.judged()]
                self.assertEqual(self.ci_run(lines, lost=1, played=6), "0 old CI events without a required list and "
                                                                       "1 old green CI events without checks left out")

    def test_neg_old_ci_event_with_a_number_as_finish_is_still_lost(self):
        """N6DRILLLEFT3: N6 could not judge the event with a list of required checks either."""
        finishes = {"a number": 7, "zero": 0, "a null": None, "a text": "GREEN", "a list": ["status"], "empty": {},
                    "a truth value": True}
        self.still_lost({**{f"{name}, ledger {result}": ci(result, required=False, finish=finish)
                            for name, finish in finishes.items() for result in ("success", "failure")},
                         "no finish key": {k: v for k, v in ci(required=False).items() if k != "finish"}})

    def test_neg_old_ci_event_with_an_unknown_status_is_still_lost(self):
        self.still_lost({f"{status!r}, ledger {result}": ci(result, required=False,
                                                            finish={**ci(result)["finish"], "status": status})
                         for status in ("WHATEVER", "CI_PENDING", "DEAD", "green", "", None, 1, ["GREEN"])
                         for result in ("success", "failure")})

    def test_neg_old_ci_event_with_a_second_fault_is_still_lost(self):
        def without(name, given):
            return {key: value for key, value in given.items() if key != name}

        def ledger(*rows):
            return "".join(json.dumps(row) + "\n" for row in rows)

        good, red = ci()["finish"], ci("failure")["finish"]
        row = {"event": "ci_result", "lane": "L1", "sha": SHA, "result": "success"}
        for required in (False, True):  # (a) lacks the list too, (b) only the check runs
            whole = ci(required=required)
            faults = {"finish of another event": {**whole, "finish": {**good, "event": "dispatch"}},
                      "finish of another lane": {**whole, "finish": {**good, "lane": "L2"}},
                      "lane a number": {**whole, "finish": {**good, "lane": 1}},
                      "sha short": {**whole, "sha": "ab"}, "sha a number": {**whole, "sha": 1},
                      "sha of no row": {**whole, "sha": f"{9:040x}"}, "no sha": without("sha", whole),
                      "no events": without("events", whole), "events empty": {**whole, "events": ""},
                      "events a null": {**whole, "events": None}, "events a list": {**whole, "events": [row]},
                      "events no JSON": {**whole, "events": "{\n"},
                      "two results": {**whole, "events": ledger(row, {**row, "result": "failure"})}}
            with self.subTest(required=required):
                self.still_lost(faults)
        self.still_lost({"red, no CI reason": ci("failure", required=False, finish={**red, "reason": "no STATUS"}),
                         "red, reason a null": ci("failure", required=False, finish={**red, "reason": None})})
        self.still_lost({f"required {value!r}": {**ci(), "required": value}
                         for value in ([], ["unit", "unit"], [""], [1], 5, None, "unit", {"unit": 1})})

    def test_neg_old_red_finish_on_a_green_ledger_is_still_lost(self):
        """Check runs are a forgiven gap only beside a GREEN finish, whether the event has a required list or not."""
        red = ci("failure")["finish"]
        self.still_lost({f"required {there}": ci(required=there, finish=red) for there in (True, False)})

    def test_old_ci_event_whose_values_differ_but_are_good_is_left_out(self):
        def lane(name, given):
            """The same input of another lane."""
            return {**given, "finish": {**given["finish"], "lane": name},
                    "events": given["events"].replace('"L1"', json.dumps(name))}

        lists = {"one name": ["x"], "three names": ["unit", "lint", "a / b"], "not ASCII": ["\u00fc"]}
        for name, given in {"another lane": lane("INT-7", ci()), "null reason gone": ci(finish={
                k: v for k, v in ci()["finish"].items() if k != "reason"}),
                **{name: {**ci(), "required": names} for name, names in lists.items()}}.items():
            with self.subTest(name):
                self.assertIn(" 1 old green", self.ci_run([event("a", given, "ci_watch"), *self.judged()], 0, 6))
        for name, given in {"green on a red ledger": ci("failure", required=False, finish=ci()["finish"]),
                            "red, another lane": lane("INT-7", ci("failure", required=False)),
                            "green, another lane": lane("INT-7", ci(required=False))}.items():
            with self.subTest(name):
                lines = [event("a", given, "ci_watch"), *self.judged()]
                self.assertTrue(self.ci_run(lines, 0, 6).startswith("1 old CI events without a required list"))

    def test_neg_event_after_the_first_checks_is_still_lost(self):
        first, *rest = self.judged()
        for name, line in {"no required": self.ci_event("late", required=False),
                           "green, no checks": self.ci_event("late")}.items():
            for place, lines in {"right after it": [first, line, *rest], "last": [first, *rest, line],
                                 "before it and again after it": [line, first, *rest, line]}.items():
                with self.subTest(name, place=place):
                    self.assertIsNone(self.ci_run(lines, lost=1, played=len({*lines}) - 1))

    def test_neg_checks_key_with_a_null_is_already_new(self):
        lines = [event("null", {**ci(), "checks": None}, "ci_watch"), *self.judged()]
        self.assertIsNone(self.ci_run(lines, lost=1, played=6))

    def test_neg_red_ci_event_without_checks_is_not_left_out(self):
        self.assertIsNone(self.ci_run([self.ci_event("red", "failure"), *self.judged()], lost=0, played=7))
        finish = ci("failure")["finish"]
        for name, bad in {"undecided red": {**finish, "reason": "no STATUS line"},
                          "pending": {**finish, "status": "CI_PENDING"}, "status a list": {**finish, "status": ["GREEN"]},
                          "a text": "GREEN", "null": None, "a list": ["status"]}.items():
            with self.subTest(name):
                line = self.ci_event("red", "failure", finish=bad)
                self.assertIsNone(self.ci_run([line, *self.judged()], lost=1, played=6))

    def test_neg_decided_green_event_without_checks_is_played(self):
        """The ledger alone says red, the conveyor GREEN: N6 decides that one, so it is no left-over."""
        line = self.ci_event("split", "failure", finish=ci()["finish"])
        self.assertEqual(drill._ADAPTERS[self.CI]["ci_watch"](json.loads(line)["inputs"]["ci_watch"])[0], "disagree")
        self.assertIsNone(self.ci_run([line, *self.judged()], lost=0, played=7))

    def test_neg_without_any_checks_event_nothing_is_left_out(self):
        red = [self.ci_event(f"red{number}", "failure") for number in range(6)]
        old = [self.ci_event("a0", required=False), self.ci_event("b0")]
        self.assertIsNone(self.ci_run([*old, *red], lost=2, played=6))

    def test_neg_input_that_is_no_object_and_one_id_with_two_contents_are_lost(self):
        for name, given in {"null": None, "a text": "checks", "a list": ["checks"], "a number": 1}.items():
            with self.subTest(name):
                # the old event after it is still old: such an input holds no "checks"
                lines = [event("bad", given, "ci_watch"), self.ci_event("b0"), *self.judged()]
                self.assertIn("0 old CI events without a required list and 1 old green",
                              self.ci_run(lines, lost=1, played=6))
        twice = [self.ci_event("two"), self.ci_event("two", required=False)]
        self.assertIsNone(self.ci_run([*twice, *self.judged()], lost=1, played=6))

    def test_neg_left_out_ci_events_do_not_count_as_enough(self):
        self.fill([*(self.ci_event(f"b{number}") for number in range(5)), *self.judged()[:2]])
        self.refused(self.run_drill(self.CI), "2 events for R17R18, needs 3; 0 old CI events without a required "
                                              "list and 5 old green CI events without checks left out")
        self.assertIs(self.on_disk(self.CI)["passed"], False)

    def test_neg_other_groups_are_unchanged(self):
        """The same old inputs beside another group's own: nothing of that group is left out for them."""
        def line(eid, inputs):
            return json.dumps({"event_id": eid, "origin": "live", "inputs": inputs})

        new = line("new", {PORT: AGREE, "ci_watch": ci(checks=True)})
        for name, old in {"no required": ci(required=False), "green, no checks": ci()}.items():
            with self.subTest(name):
                self.fill([line("bad", {PORT: UNKNOWN, "ci_watch": old}), new, *clean()])
                self.assertIsNone(self.fails_with(lost=1, doubled=0).reason)
        self.fill([line("r0", {"reader": {**PASSED, "more": 1}, "ci_watch": ci()}),
                   line("r1", {"reader": PASSED, "ci_watch": ci()}),
                   line("new", {"reader": BLOCKED, "ci_watch": ci(checks=True)}), *clean(4, BLOCKED, "reader")])
        result = self.run_drill("R26")
        self.assertEqual((result.receipt["lost"], result.reason),
                         (1, "1 events left out: the reader does not judge their status"))


def train(*lacks, number=1, **over):
    """An intseq input as its writer makes it, with one candidate; ``lacks`` are the fields it does not hold."""
    row = {"id": f"INT{number}", "picks": [f"{number:040x}"], "files": [f"jarvis/x{number}.py"], "key": "auto",
           "protected": False, "patch_ids": [f"{number + 100:040x}"], "age_s": 5, "base": SHA, **over}
    return {"candidates": [{name: value for name, value in row.items() if name not in lacks}], "main_sha": SHA,
            "events": [{"event": "dispatch", "lane": "INT1"}]}


class OldTrainEventTests(Base):
    """N6DRILLLEFT2: intseq events from before their writer stored every candidate field."""
    TRAIN = "R31"
    LACKS = ("picks", "key", "protected", "patch_ids", "age_s")  # what the first events of the real inbox lack

    def line(self, eid, given):
        return event(eid, given, "intseq")

    def judged(self):
        """Six decided events; the first complete one is the first of them."""
        return [self.line(f"new{number}", train()) for number in range(6)]

    def train_run(self, lines, lost, played):
        self.fill(lines)
        result = self.run_drill(self.TRAIN)
        self.assertIsInstance(result, drill.Drill)
        self.assertEqual(self.on_disk(self.TRAIN),
                         {**RECEIPT, "group": self.TRAIN, "passed": lost == 0, "lost": lost})
        self.assertEqual((result.receipt, result.n6 + result.conveyor), (self.on_disk(self.TRAIN), played))
        return result.reason

    def both(self, *candidates, **over):
        """One input with the candidates of several."""
        return {**train(), "candidates": [one for given in candidates for one in given["candidates"]], **over}

    def test_old_train_event_without_a_candidate_field_is_left_out_by_name(self):
        old = [self.line(f"a{number}", train(*self.LACKS)) for number in range(3)]
        self.assertEqual(self.train_run([*old, *self.judged()], lost=0, played=6),
                         "3 old train events without all candidate fields left out")
        for field in sorted(intseq._REQUIRED):
            with self.subTest(field):
                self.assertEqual(self.train_run([self.line("a", train(field)), *self.judged()], lost=0, played=6),
                                 "1 old train events without all candidate fields left out")
        beside = {"a complete candidate": self.both(train(), train("key", number=2)),
                  "an optional field": train("key", contracts=["c"])}
        for name, given in beside.items():
            with self.subTest(name):
                self.assertEqual(self.train_run([self.line("a", given), *self.judged()], lost=0, played=6),
                                 "1 old train events without all candidate fields left out")
        self.assertIsNone(self.train_run(self.judged(), lost=0, played=6))
        # a line of another group before the first complete one is stepped over
        lines = [*clean(1), self.line("a", train("key")), *self.judged()]
        self.assertEqual(self.train_run(lines, lost=0, played=6),
                         "1 old train events without all candidate fields left out")

    def test_neg_event_after_the_first_complete_one_is_still_lost(self):
        first, *rest = self.judged()
        line = self.line("late", train(*self.LACKS))
        for place, lines in {"right after it": [first, line, *rest], "last": [first, *rest, line],
                             "before it and again after it": [line, first, *rest, line]}.items():
            with self.subTest(place):
                self.assertIsNone(self.train_run(lines, lost=1, played=6))
        # complete is about the fields only: an undecided event that holds them all starts the new ones too
        for name, given in {"a wrong value": train(age_s=-1), "an unexpected field": train(more=1)}.items():
            with self.subTest(name):
                self.assertIsNone(self.train_run([self.line("bad", given), line, *rest], lost=2, played=5))

    def test_neg_undecided_for_another_reason_is_still_lost(self):
        lacking = train(*self.LACKS)
        plain = {"a wrong value": train(age_s=-1), "an unexpected field": train(more=1),
                 "no shared id": train(number=2), "main_sha": {**train(), "main_sha": "x"}}
        no_rows = {"no candidates": {**train(), "candidates": []}, "candidates a null": {**train(), "candidates": None},
                   "candidates an object": {**train(), "candidates": lacking["candidates"][0]},
                   "no candidates key": {"main_sha": SHA, "events": []},
                   "a text": {**train(), "candidates": ["INT1"]}, "null": None, "input a text": "candidates",
                   "input a list": ["candidates"], "input a number": 1}
        two = {"no mapping beside it": {**lacking, "candidates": [*lacking["candidates"], "INT2"]},
               "unexpected field in it": train("key", more=1),
               "unexpected field beside it": self.both(lacking, train(number=2, more=1)),
               "a wrong value beside it": self.both(lacking, train(number=2, age_s=-1)),
               "bad main_sha": {**lacking, "main_sha": "x"},
               "no main_sha": {name: value for name, value in lacking.items() if name != "main_sha"}}
        for name, given in {**plain, **no_rows, **two}.items():
            with self.subTest(name, place="new"):
                self.assertIsNone(self.train_run([*self.judged(), self.line("bad", given)], lost=1, played=6))
        for name, given in {**no_rows, **two}.items():
            with self.subTest(name, place="old"):
                # the old event after it is still old: such an input is not a complete one
                lines = [self.line("bad", given), self.line("a", lacking), *self.judged()]
                self.assertEqual(self.train_run(lines, lost=1, played=6),
                                 "1 old train events without all candidate fields left out")
        twice = [self.line("two", lacking), self.line("two", train("key"))]
        self.assertIsNone(self.train_run([*twice, *self.judged()], lost=1, played=6))

    def test_neg_old_event_with_a_second_fault_is_still_lost(self):
        """N6DRILLLEFT2FIX: the candidate lacks a field, and N6 could not judge the event with the field either."""
        def lacks(*fields, **over):
            """An input whose one candidate lacks ``fields`` and holds ``over``."""
            return train(*(fields or ("picks",)), **over)

        whole, other = train(), f"{9:040x}"
        in_it = {"age_s below 0": lacks(age_s=-1), "age_s a truth value": lacks(age_s=True), "key": lacks(key="x"),
                 "base": lacks(base="zz"), "id": lacks(id=7), "protected": lacks(protected="no"),
                 "files": lacks(files=["C:/x"]), "contracts": lacks(contracts=5),
                 "a null that is there": lacks(age_s=None), "patch_ids empty": lacks(patch_ids=[]),
                 "patch_ids twice the same": lacks(patch_ids=[other, other]),
                 "picks no sha": lacks("patch_ids", picks=["x"]), "picks a text": lacks("patch_ids", picks=other),
                 "picks a number": lacks("patch_ids", picks=5),
                 "protected and key do not go together": lacks(protected=True, key="auto"),
                 "one of many fields": train("picks", "key", "protected", "patch_ids", age_s=-1)}
        beside = {"one id": self.both(whole, lacks()),
                  "one id, both lack a field": self.both(lacks(), train("key", number=2, id="INT1")),
                  "one patch-id": self.both(whole, train("key", number=2, patch_ids=[f"{101:040x}"])),
                  "one patch-id, both lack a field": self.both(
                      lacks(), train("key", number=2, patch_ids=[f"{101:040x}"]))}
        records = {"a text": "INT1", "a null": None, "a number": 1, "an object": {"event": "dispatch", "lane": "INT1"},
                   "an empty record": [{}], "a record that is a text": ["INT1"], "no lane": [{"event": "dispatch"}],
                   "lane a number": [{"event": "dispatch", "lane": 1}],
                   "lane of no candidate": [{"event": "dispatch", "lane": "INT2"}], "no record": []}
        cases = {**in_it, **beside, **{f"events: {name}": {**lacks(), "events": value}
                                       for name, value in records.items()},
                 "no events key": {name: value for name, value in lacks().items() if name != "events"},
                 "no id and a lane that is no INT": {**lacks("id"), "events": [{"event": "dispatch", "lane": "X1"}]}}
        for name, given in cases.items():
            with self.subTest(name):
                self.assertIsNone(self.train_run([self.line("bad", given), *self.judged()], lost=1, played=6))

    def test_old_event_whose_fields_differ_but_are_good_is_left_out(self):
        two = [f"{number:040x}" for number in (7, 8)]
        cases = {"no id beside a complete candidate": self.both(train("id"), train(number=2)),
                 "no id beside the dispatched candidate": self.both(train(), train("id", number=2)),
                 "no id and one lane that is no INT": self.both(train(), train("id", number=2), events=[
                     {"event": "dispatch", "lane": lane} for lane in ("X1", "INT1")]),
                 "no id in two": self.both(train("id"), train("id", number=2)),
                 "two picks, no patch_ids": train("patch_ids", picks=two),
                 "two patch_ids, no picks": train("picks", patch_ids=two),
                 "protected, no key": train("key", protected=True),
                 "manual, no protected": train("protected", key="manual"),
                 "auto, no protected": train("protected"), "no field at all": train(*intseq._REQUIRED),
                 "two that lack all": self.both(train(*self.LACKS), train(*self.LACKS, number=2)),
                 "another base": train("picks", base=f"{9:040x}")}
        for name, given in cases.items():
            with self.subTest(name):
                self.assertEqual(self.train_run([self.line("a", given), *self.judged()], lost=0, played=6),
                                 "1 old train events without all candidate fields left out")

    def test_neg_without_a_complete_event_nothing_is_left_out(self):
        old = [self.line(f"a{number}", train(*self.LACKS)) for number in range(3)]
        self.assertIsNone(self.train_run(old, lost=3, played=0))
        # one complete candidate is not a complete event
        mixed = self.line("mixed", self.both(train(), train("key", number=2)))
        self.assertIsNone(self.train_run([*old, mixed], lost=4, played=0))

    def test_neg_decided_old_event_is_played(self):
        """An adapter that can judge the event without the field: there is nothing to leave out."""
        judge = drill._ADAPTERS[self.TRAIN]["intseq"]
        with mock.patch.dict(drill._ADAPTERS[self.TRAIN], {"intseq": lambda given: judge(given) or ("agree", "")}):
            self.assertIsNone(self.train_run([self.line("a", train("key")), *self.judged()], lost=0, played=7))

    def test_neg_left_out_train_events_do_not_count_as_enough(self):
        self.fill([*(self.line(f"a{number}", train("key")) for number in range(5)), *self.judged()[:2]])
        self.refused(self.run_drill(self.TRAIN), "2 events for R31, needs 3; 5 old train events without all "
                                                 "candidate fields left out")
        self.assertIs(self.on_disk(self.TRAIN)["passed"], False)

    def test_neg_other_groups_are_unchanged(self):
        """The same old input beside another group's own: nothing of that group is left out for it."""
        def line(eid, inputs):
            return json.dumps({"event_id": eid, "origin": "live", "inputs": inputs})

        old = train(*self.LACKS)
        self.fill([line("bad", {PORT: UNKNOWN, "intseq": old}), line("new", {PORT: AGREE, "intseq": train()}),
                   *clean()])
        self.assertIsNone(self.fails_with(lost=1, doubled=0).reason)
        # the CI watch keeps its own first event of the new form: a complete train event does not start it
        self.fill([line("bad", {"ci_watch": ci("failure", finish=None), "intseq": old}),
                   line("new", {"ci_watch": ci("failure"), "intseq": train()}),
                   line("b0", {"ci_watch": ci(), "intseq": train()}),
                   *(line(f"c{number}", {"ci_watch": ci(checks=True)}) for number in range(4))])
        result = self.run_drill("R17R18")
        self.assertEqual((result.receipt["lost"], result.reason),
                         (1, "0 old CI events without a required list and 1 old green CI events without "
                             "checks left out"))
        self.fill([line("r0", {"reader": {**PASSED, "more": 1}, "intseq": old}),
                   line("r1", {"reader": PASSED, "intseq": old}),
                   line("new", {"reader": BLOCKED, "intseq": train()}), *clean(4, BLOCKED, "reader")])
        result = self.run_drill("R26")
        self.assertEqual((result.receipt["lost"], result.reason),
                         (1, "1 events left out: the reader does not judge their status"))


class CommandLineTests(Base):
    def run_cli(self, *extra):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = drill.main(["--group", GROUP, "--root", str(self.root), "--inbox", str(self.inbox),
                               "--receipts", str(self.receipts), *extra])
        return code, out.getvalue(), err.getvalue()

    def test_exit_codes(self):
        code, out, _ = self.run_cli()
        self.assertEqual((code, json.loads(out)["receipt"]), (0, self.on_disk()))
        self.fill([*clean(), "{"])
        code, out, _ = self.run_cli()
        self.assertEqual((code, json.loads(out)["reason"]), (1, "unreadable line 7"))
        code, out, err = self.run_cli("--group", "R99")
        self.assertEqual((code, out, err), (2, "", "REFUSED: unknown group\n"))

    def test_run_as_a_script(self):
        script = str(ROOT / "scripts" / "n6_group_drill.py")
        argv = [script, "--group", "R99", "--root", "r", "--inbox", "i", "--receipts", "d"]
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as stop:
            runpy.run_path(script, run_name="__main__")
        self.assertEqual(stop.exception.code, 2)

    def test_every_path_must_be_given(self):
        full = {"--group": GROUP, "--root": "r", "--inbox": "i", "--receipts": "d"}
        for missing in full:
            argv = [part for name, value in full.items() if name != missing for part in (name, value)]
            with self.subTest(missing), contextlib.redirect_stderr(io.StringIO()) as err, \
                    self.assertRaises(SystemExit):
                drill.main(argv)
            self.assertIn(missing, err.getvalue())

    def test_neg_argv_that_is_no_list_of_texts_is_refused(self):
        for argv in (42, "abc", b"abc", [1], ["--group", None], {"--group": GROUP}, 0, False):
            with self.subTest(argv=argv), contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(drill.main(argv), 2)
            self.assertEqual(err.getvalue(), "REFUSED: argv must be a list of texts\n")

    def test_neg_wrong_typed_arguments_are_refused_not_raised(self):
        class Hostile:
            def __fspath__(self):
                raise RuntimeError("no path")
        for name in ("group", "root", "inbox", "receipts", "now"):
            for value in (None, [], {}, b"x", "\0", 1.5, object(), Hostile()):
                with self.subTest(name=name, value=value):
                    self.assertIsInstance(self.run_drill(**{name: value}), drill.Refused)
        self.assertEqual([*self.root.iterdir(), *self.receipts.iterdir()], [])


if __name__ == "__main__":
    unittest.main()
