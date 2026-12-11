"""N6GATE2 (K183): build/n6/LIMITED_ON is on only as a JSON record bound to a valid Faz 1
sign-off. Table-driven; every row runs in its own temp root, never the live build/n6."""

from __future__ import annotations

import _winapi
import contextlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from jarvis import n6_gate
from tests import adversarial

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


# N6GATE2C (K197): the bytes must say exactly one thing. Raw bytes, since json.dumps never repeats a key.
OPEN = b'"opened_at": "2026-12-02T00:00:00Z"'
SIGN = b'"signed_at": "2026-12-01T00:00:00Z"'
DUP_ROWS = [
    # the three CLREV-N6GATE2B F1 reproductions: last-wins would read each as signed
    ("rec_decision_k170_then_k171",
     b'{"signoff_id": "faz1", "decision": "K170", "decision": "K171", ' + OPEN + b"}", so(), "record_duplicate_key"),
    ("rec_signoff_id_other_then_faz1",
     b'{"signoff_id": "other", "signoff_id": "faz1", "decision": "K171", ' + OPEN + b"}", so(), "record_duplicate_key"),
    ("rec_opened_at_old_then_new",
     b'{"signoff_id": "faz1", "decision": "K171", "opened_at": "2026-11-01T00:00:00Z", ' + OPEN + b"}", so(),
     "record_duplicate_key"),
    ("rec_escaped_duplicate",
     b'{"signoff_id": "faz1", "decision": "K170", "\\u0064ecision": "K171", ' + OPEN + b"}", so(),
     "record_duplicate_key"),
    ("rec_nested_duplicate",
     b'{"signoff_id": "faz1", "decision": "K171", "opened_at": {"a": 1, "a": 2}}', so(), "record_duplicate_key"),
    ("so_decision_k170_then_k171",
     rec(), b'{"id": "faz1", "decision": "K170", "decision": "K171", ' + SIGN + b"}", "signoff_duplicate_key"),
    ("so_id_other_then_faz1",
     rec(), b'{"id": "other", "id": "faz1", "decision": "K171", ' + SIGN + b"}", "signoff_duplicate_key"),
    ("so_signed_at_new_then_old",
     rec(), b'{"id": "faz1", "decision": "K171", "signed_at": "2027-01-01T00:00:00Z", ' + SIGN + b"}",
     "signoff_duplicate_key"),
    ("so_nested_duplicate_in_extra_key",
     rec(), b'{"id": "faz1", "decision": "K171", ' + SIGN + b', "by": {"n": "a", "n": "b"}}', "signoff_duplicate_key"),
    ("so_duplicate_inside_a_list",
     rec(), b'{"id": "faz1", "decision": "K171", ' + SIGN + b', "by": [[{"n": 1, "n": 1}]]}', "signoff_duplicate_key"),
]
BYTE_ROWS = [
    ("rec_bom", b"\xef\xbb\xbf" + rec(), so(), "record_bom"),
    ("so_bom", rec(), b"\xef\xbb\xbf" + so(), "signoff_bom"),
    ("rec_nan_value", b'{"signoff_id": "faz1", "decision": "K171", "opened_at": NaN}', so(), "record_nonfinite"),
    ("rec_infinity_value", b'{"signoff_id": "faz1", "decision": "K171", "opened_at": Infinity}', so(),
     "record_nonfinite"),
    ("so_nan_extra", rec(), so()[:-1] + b', "x": NaN}', "signoff_nonfinite"),
    ("so_infinity_extra", rec(), so()[:-1] + b', "x": Infinity}', "signoff_nonfinite"),
    ("so_minus_infinity_extra", rec(), so()[:-1] + b', "x": -Infinity}', "signoff_nonfinite"),
    ("so_overflow_extra", rec(), so()[:-1] + b', "x": [1e400]}', "signoff_nonfinite"),
    ("rec_oversize", rec() + b" " * n6_gate.CAP, so(), "record_oversize"),
    ("so_oversize", rec(), so() + b" " * n6_gate.CAP, "signoff_oversize"),
    ("rec_empty", b"", so(), "record_empty"),
    ("so_empty", rec(), b"\t\n", "signoff_empty"),
    # depth 5000 cannot fit under CAP (depth ~2000 parses fine), so the size cap is what refuses it
    ("rec_deep_list", adversarial.deep_json().encode(), so(), "record_oversize"),
    ("so_deep_object", rec(), b'{"a":' * 5000 + b"1" + b"}" * 5000, "signoff_oversize"),
    ("rec_opened_at_int", rec(opened_at=1), so(), "record_opened_at"),
    ("so_id_bool", rec(), so(id=True), "signoff_id_mismatch"),
    ("so_id_int", rec(), so(id=1), "signoff_id_mismatch"),
    ("so_decision_bool", rec(), so(decision=True), "signoff_decision"),
    ("so_signed_at_bool", rec(), so(signed_at=True), "signoff_signed_at"),
    ("so_id_reserved_name", rec(), so(id="CON"), "signoff_id_mismatch"),
]
RESERVED = ("CON", "PRN", "AUX", "NUL", "COM1", "LPT9", "con", "Nul", "com0", "LPT0")
PLAIN_IDS = {"DATA"}  # matches the id pattern and is no device name: read, then missing


def _hostile_json_reason(tag, text):
    """Expected reason when a whole file is one HOSTILE_JSON entry."""
    if text.startswith('{"value": "a", "value"'):
        return f"{tag}_duplicate_key"
    if text in ("1e400", "NaN", "Infinity", "-Infinity"):
        return f"{tag}_nonfinite"
    if text.startswith("{"):
        return f"{tag}_keys"
    return f"{tag}_not_object"  # 10**400 parses as a plain int


class TestHardenedParsing(unittest.TestCase):
    run_row = TestLimitedGate.run_row

    def assert_off(self, gate, reason):
        self.assertEqual(gate.reason, reason)
        self.assertFalse(gate.on)

    def test_clean_signed_record_is_still_on(self):
        self.assertEqual(self.run_row(rec(), so(), "faz1"), n6_gate.Gate(True, "signed", "faz1"))

    def test_contradicting_and_duplicate_keys_are_off(self):
        for row, record, signoff, reason in DUP_ROWS:
            with self.subTest(row=row):
                self.assert_off(self.run_row(record, signoff, "faz1"), reason)

    def test_bom_nonfinite_size_depth_and_types_are_off(self):
        for row, record, signoff, reason in BYTE_ROWS:
            with self.subTest(row=row):
                self.assert_off(self.run_row(record, signoff, "faz1"), reason)

    def test_hostile_json_corpus_in_both_files(self):
        def check(text):
            raw = text.encode()
            self.assert_off(self.run_row(raw, so(), "faz1"), _hostile_json_reason("record", text))
            self.assert_off(self.run_row(rec(), raw, "faz1"), _hostile_json_reason("signoff", text))
        adversarial.each(self, adversarial.HOSTILE_JSON, check)

    def test_hostile_path_parts_as_the_signoff_id(self):
        reserved = {v.upper() for v in RESERVED}

        def check(value):
            if value.upper() in reserved:
                reason = "record_signoff_id_reserved"
            elif value in PLAIN_IDS:
                reason = "signoff_missing"
            else:
                reason = "record_signoff_id_pattern"
            self.assert_off(self.run_row(rec(signoff_id=value), so(id=value), "faz1"), reason)
        adversarial.each(self, (*adversarial.HOSTILE_PATH_PARTS, *RESERVED), check)

    def link_row(self, tag, make):
        """Valid bytes on both sides; make(real, target) turns the `tag` file into something else."""
        with tempfile.TemporaryDirectory() as tmp:
            n6 = Path(tmp) / "build" / "n6"
            (n6 / "signoff").mkdir(parents=True)
            files = {"record": (n6 / "LIMITED_ON", rec()), "signoff": (n6 / "signoff" / "faz1.json", so())}
            for name, (path, data) in files.items():
                if name != tag:
                    path.write_bytes(data)
            target, data = files[tag]
            real = Path(tmp) / "real"
            real.write_bytes(data)
            with make(real, target):
                return n6_gate.limited_gate(tmp)

    def test_links_and_non_regular_files_are_off(self):
        for make, kind in ((_symlink, "link"), (_junction, "link"), (_char_device, "unreadable")):
            for tag in ("record", "signoff"):
                with self.subTest(make=make.__name__, tag=tag):
                    self.assert_off(self.link_row(tag, make), f"{tag}_{kind}")


def _fake_mode(target, mode):
    real_lstat = os.lstat
    fake = os.stat_result((mode | 0o644, 0, 0, 1, 0, 0, 100, 0, 0, 0), {"st_file_attributes": 0})
    return mock.patch.object(n6_gate, "_lstat", lambda p: fake if Path(p) == target else real_lstat(p))


def _symlink(real, target):
    try:
        os.symlink(real, target)  # a link to a valid file: following it would read as signed
    except OSError:  # no symlink privilege: the gate must still see a link mode
        target.write_bytes(real.read_bytes())
        return _fake_mode(target, stat.S_IFLNK)
    return contextlib.nullcontext()


def _junction(real, target):
    real.unlink()
    real.mkdir()
    _winapi.CreateJunction(str(real), str(target))
    return contextlib.nullcontext()


def _char_device(real, target):
    target.write_bytes(real.read_bytes())  # valid bytes behind a mode that is no regular file
    return _fake_mode(target, stat.S_IFCHR)


if __name__ == "__main__":
    unittest.main()
