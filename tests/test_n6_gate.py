"""N6GATE2 (K183): build/n6/LIMITED_ON is on only as a JSON record bound to a valid Faz 1
sign-off. Table-driven; every row runs in its own temp root, never the live build/n6."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from jarvis import n6_gate

SIGNED = {"id": "faz1", "decision": "K171", "signed_at": "2026-12-01T00:00:00Z"}
RECORD = {"signoff_id": "faz1", "decision": "K171", "opened_at": "2026-12-02T00:00:00+00:00"}
NOV14 = b"on 2026-11-14 by orchestrator (Faz 1 limited run)\n"


def rec(**kw):
    return json.dumps({**RECORD, **kw}).encode()


def so(**kw):
    return json.dumps({**SIGNED, **kw}).encode()


# (name, LIMITED_ON bytes or None, sign-off bytes or None, sign-off file name, expected reason)
ROWS = [
    ("valid", rec(), so(), "faz1", "signed"),
    ("same_instant", rec(opened_at="2026-12-01T00:00:00+00:00"), so(), "faz1", "signed"),
    ("extra_signoff_key_ok", rec(), so(by="Salih"), "faz1", "signed"),
    ("absent", None, so(), "faz1", "record_missing"),
    ("nov14_plain_text", NOV14, so(), "faz1", "record_not_json"),
    ("empty_file", b"", so(), "faz1", "record_empty"),
    ("whitespace_file", b" \r\n", so(), "faz1", "record_empty"),
    ("oversize", b" " * n6_gate.CAP + rec(), so(), "faz1", "record_oversize"),
    ("not_utf8", b"\xff" + rec(), so(), "faz1", "record_not_utf8"),
    ("json_list", b"[1]", so(), "faz1", "record_not_object"),
    ("json_bool", b"true", so(), "faz1", "record_not_object"),
    ("missing_key", json.dumps({"signoff_id": "faz1", "decision": "K171"}).encode(), so(), "faz1",
     "record_keys"),
    ("extra_key", rec(by="x"), so(), "faz1", "record_keys"),
    ("id_bool", rec(signoff_id=True), so(), "faz1", "record_signoff_id_type"),
    ("id_dotdot", rec(signoff_id=".."), so(), "faz1", "record_signoff_id_pattern"),
    ("id_slash", rec(signoff_id="../faz1"), so(), "faz1", "record_signoff_id_pattern"),
    ("id_backslash", rec(signoff_id="..\\faz1"), so(), "faz1", "record_signoff_id_pattern"),
    ("id_empty", rec(signoff_id=""), so(), "faz1", "record_signoff_id_pattern"),
    ("id_too_long", rec(signoff_id="a" * 65), so(), "faz1", "record_signoff_id_pattern"),
    ("decision_wrong", rec(decision="K170"), so(), "faz1", "record_decision"),
    ("decision_bool", rec(decision=True), so(), "faz1", "record_decision"),
    ("opened_not_utc", rec(opened_at="2026-12-02T03:00:00+03:00"), so(), "faz1", "record_opened_at"),
    ("opened_naive", rec(opened_at="2026-12-02T00:00:00"), so(), "faz1", "record_opened_at"),
    ("opened_garbage", rec(opened_at="yesterdayZ"), so(), "faz1", "record_opened_at"),
    ("opened_bool", rec(opened_at=True), so(), "faz1", "record_opened_at"),
    ("unsigned", rec(), None, "faz1", "signoff_missing"),
    ("signoff_other_name", rec(), so(), "faz2", "signoff_missing"),
    ("signoff_empty", rec(), b"", "faz1", "signoff_empty"),
    ("signoff_oversize", rec(), b" " * n6_gate.CAP + so(), "faz1", "signoff_oversize"),
    ("signoff_not_utf8", rec(), b"\xfe" + so(), "faz1", "signoff_not_utf8"),
    ("signoff_plain_text", rec(), b"signed by Salih\n", "faz1", "signoff_not_json"),
    ("signoff_list", rec(), b"[]", "faz1", "signoff_not_object"),
    ("signoff_missing_key", rec(), json.dumps({"id": "faz1", "decision": "K171"}).encode(), "faz1",
     "signoff_keys"),
    ("signoff_mismatch", rec(), so(id="faz2"), "faz1", "signoff_id_mismatch"),
    ("signoff_decision", rec(), so(decision="K999"), "faz1", "signoff_decision"),
    ("signoff_signed_at", rec(), so(signed_at="2026-12-01"), "faz1", "signoff_signed_at"),
    ("older_than_signoff", rec(opened_at="2026-11-30T23:59:59Z"), so(), "faz1", "older_than_signoff"),
]


class TestLimitedGate(unittest.TestCase):
    def run_row(self, record, signoff, name):
        with tempfile.TemporaryDirectory() as tmp:
            n6 = Path(tmp) / "build" / "n6"
            (n6 / "signoff").mkdir(parents=True)
            if record is not None:
                (n6 / "LIMITED_ON").write_bytes(record)
            if signoff is not None:
                (n6 / "signoff" / f"{name}.json").write_bytes(signoff)
            return n6_gate.limited_gate(tmp)

    def test_table(self):
        for row, record, signoff, name, reason in ROWS:
            with self.subTest(row=row):
                gate = self.run_row(record, signoff, name)
                self.assertEqual(gate.reason, reason)
                self.assertIs(gate.on, reason == "signed")

    def test_on_carries_the_signoff_id(self):
        self.assertEqual(self.run_row(rec(), so(), "faz1"), n6_gate.Gate(True, "signed", "faz1"))

    def test_negative_reasons_are_distinct_per_kind(self):
        # empty vs plain text and bool vs str each get their own reason
        reasons = {row: reason for row, _, _, _, reason in ROWS}
        self.assertNotEqual(reasons["empty_file"], reasons["nov14_plain_text"])
        self.assertNotEqual(reasons["id_bool"], reasons["id_dotdot"])
        self.assertEqual(len({r for r in reasons.values() if r != "signed"}), 22)

    def test_traversal_id_never_reads_outside_signoff(self):
        # a sign-off planted where "../faz1" would resolve still leaves the gate off
        with tempfile.TemporaryDirectory() as tmp:
            n6 = Path(tmp) / "build" / "n6"
            (n6 / "signoff").mkdir(parents=True)
            (n6 / "faz1.json").write_bytes(so(id="../faz1"))
            (n6 / "LIMITED_ON").write_bytes(rec(signoff_id="../faz1"))
            self.assertEqual(n6_gate.limited_gate(tmp).reason, "record_signoff_id_pattern")

    def test_a_directory_in_place_of_the_record_is_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "build" / "n6" / "LIMITED_ON").mkdir(parents=True)
            gate = n6_gate.limited_gate(tmp)
            self.assertFalse(gate.on)
            self.assertEqual(gate.reason, "record_unreadable")


if __name__ == "__main__":
    unittest.main()
