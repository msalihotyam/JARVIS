"""CONVRECEIPT1: the pure reader of the conveyor's control receipts (temp-free, fakes only)."""
import ast
import json
from pathlib import Path
import unittest

from jarvis import conv_request
from jarvis.face import conv_receipts as cr
from jarvis.face.conv_receipts import Applied, NoReceipt, Pending, Refused
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

SOURCE = Path(cr.__file__).read_text(encoding="utf-8")
ID = "0123456789abcdef0123456789abcdef"
ID2 = "fedcba9876543210fedcba9876543210"
T0 = 1_800_000_000


def item(**changes):
    row = {"id": ID, "action": "pause", "result": "applied", "reason": None, "at": "2026-12-06T10:00:00Z"}
    row.update(changes)
    return row


def board(items, **extra):
    return json.dumps({"updated": "2026-12-06T10:00:00Z", "control_receipts": items, **extra}).encode()


def look(raw, request_id=ID, now=T0, requested=T0):
    return cr.read(raw).lookup(request_id, now, requested)


class ReadTests(unittest.TestCase):
    def test_applied_and_refused_with_reason(self) -> None:  # acceptance 2, 3
        raw = board([item(), item(id=ID2, action="stop_slice", result="refused", reason="lane busy")])
        self.assertEqual(look(raw), Applied())
        self.assertEqual(look(raw, ID2), Refused("lane busy"))
        self.assertEqual(look(raw, ID2).word, "refused")
        self.assertEqual(look(raw).word, "applied")

    def test_every_action_of_the_request_enum_is_read(self) -> None:  # acceptance 2
        self.assertEqual(cr.ACTIONS, conv_request.ACTIONS)
        for action in sorted(cr.ACTIONS):
            self.assertEqual(look(board([item(action=action)])), Applied(), action)

    def test_twenty_items_are_read_twentyone_all_ignored(self) -> None:  # acceptance 1, negative 3
        twenty = [item(id=f"{n:032x}") for n in range(19)] + [item()]
        self.assertEqual(look(board(twenty)), Applied())
        self.assertEqual(look(board(twenty + [item(id=ID2)])), Pending())
        self.assertEqual(look(board(twenty + [item(id=ID2)]), ID2), Pending())

    def test_not_a_list_ignores_all(self) -> None:  # contract: not a list
        for value in ({"0": item()}, item(), "x", None, 1, True):
            self.assertEqual(look(board(value)), Pending(), value)
        self.assertEqual(look(json.dumps({"updated": "x"}).encode()), Pending())
        self.assertEqual(look(json.dumps([item()]).encode()), Pending())

    def test_duplicate_top_level_key_ignores_all(self) -> None:  # byte-level: duplicate keys
        raw = b'{"control_receipts": [], "control_receipts": [' + json.dumps(item()).encode() + b"]}"
        self.assertEqual(look(raw), Pending())

    def test_raw_must_be_bounded_utf8_bytes(self) -> None:  # outer boundary
        good = board([item()])
        self.assertEqual(look(good.decode()), Pending())
        self.assertEqual(look(bytearray(good)), Pending())
        self.assertEqual(look(good + b" " * (cr.MAX_BYTES - len(good))), Applied())
        self.assertEqual(look(good + b" " * (cr.MAX_BYTES - len(good) + 1)), Pending())
        self.assertEqual(look(good.replace(b"pause", b"pa\xffse")), Pending())
        self.assertEqual(look(good.decode().encode("utf-16")), Pending())

    def test_hostile_json_never_raises(self) -> None:  # no public function raises
        each(self, HOSTILE_JSON + (deep_json(),), lambda text: self.assertEqual(look(text.encode()), Pending()))
        each(self, (None, 1, [], object()), lambda raw: self.assertEqual(look(raw), Pending()))

    def test_same_board_gives_the_same_view_on_both_setups(self) -> None:  # GERÇEK KURULUMLAR
        raw = board([item(), item(id=ID2, result="refused", reason="held")])
        local, remote = cr.read(raw), cr.read(bytes(raw))  # Predator local / Nitro remote window
        for request_id in (ID, ID2, "f" * 32):
            self.assertEqual(local.lookup(request_id, T0 + 5, T0), remote.lookup(request_id, T0 + 5, T0))


class ItemTests(unittest.TestCase):
    def assert_skipped(self, row) -> None:
        self.assertEqual(look(board([row])), Pending(), row)
        self.assertEqual(look(board([row, item(id=ID2)]), ID2), Applied(), row)  # only that item

    def test_exact_key_set(self) -> None:  # contract: exact key set
        for key in sorted(cr.KEYS):
            row = item()
            del row[key]
            self.assert_skipped(row)
        self.assert_skipped(item(extra=1))
        self.assert_skipped(["id", "action", "result", "reason", "at"])
        self.assert_skipped("x")

    def test_duplicate_key_inside_an_item_skips_it(self) -> None:  # byte-level: duplicate keys
        row = json.dumps(item(result="refused", reason="r")).encode()[:-1] + b', "result": "applied"}'
        raw = b'{"control_receipts": [' + row + b", " + json.dumps(item(id=ID2)).encode() + b"]}"
        self.assertEqual(look(raw), Pending())
        self.assertEqual(look(raw, ID2), Applied())

    def test_result_must_be_exact(self) -> None:  # contract: unknown result; negative 1
        for result in ("applied ", " applied", "Applied", "REFUSED", "pending", "", None, 1, True, ["applied"]):
            self.assert_skipped(item(result=result))

    def test_unknown_action_is_skipped(self) -> None:  # contract: unknown action
        for action in ("Pause", "pause ", "reboot", "", None, 1, ["pause"]):
            self.assert_skipped(item(action=action))

    def test_id_must_be_32_lower_hex(self) -> None:
        for request_id in (ID.upper(), ID[:-1], ID + "0", ID + "\n", "g" * 32, None, 1, [ID]):
            self.assert_skipped(item(id=request_id))

    def test_reason_length_and_type(self) -> None:  # acceptance 2: reason <= 80 or null
        self.assertEqual(look(board([item(result="refused", reason="r" * 80)])), Refused("r" * 80))
        self.assertEqual(look(board([item(result="refused", reason="")])), Refused(""))
        self.assertEqual(look(board([item(result="refused")])), Refused(None))
        self.assert_skipped(item(result="refused", reason="r" * 81))
        each(self, HOSTILE_NUMBERS[:2] + (1, ["x"], {"x": 1}), lambda v: self.assert_skipped(item(reason=v)))

    def test_reason_with_a_control_character_is_skipped(self) -> None:  # contract: control character
        for char in ("\x00", "\x07", "\t", "\n", "\r", "\x1b", "\x7f", "\x85", "\x9b"):
            self.assert_skipped(item(result="refused", reason=f"a{char}b"))
        controls = [text for text in HOSTILE_TEXT if any(ord(c) < 32 or 127 <= ord(c) < 160 for c in text)]
        self.assertGreaterEqual(len(controls), 8)
        each(self, controls, lambda text: self.assert_skipped(item(result="refused", reason=text)))

    def test_at_must_be_iso_8601_utc(self) -> None:  # acceptance 2: at ISO-8601 UTC
        for at in ("2026-12-06T10:00:00.123456Z", "2026-12-06T10:00:00+00:00", "2024-02-29T23:59:59Z"):
            self.assertEqual(look(board([item(at=at)])), Applied(), at)
        for at in ("2026-12-06T10:00:00", "2026-12-06T10:00:00+03:00", "2026-12-06 10:00:00Z",
                   "2026-13-06T10:00:00Z", "2026-00-06T10:00:00Z", "2026-02-29T10:00:00Z", "2100-02-29T10:00:00Z",
                   "2026-04-31T10:00:00Z", "2026-12-00T10:00:00Z", "2026-12-06T24:00:00Z",
                   "2026-12-06T10:60:00Z", "2026-12-06T10:00:60Z", "2026-12-06T10:00:00Z\n",
                   "٢٠٢٦-12-06T10:00:00Z", "", None, 1_800_000_000):
            self.assert_skipped(item(at=at))

    def test_same_id_applied_and_refused_is_refused(self) -> None:  # negative 2
        applied, refused = item(), item(result="refused", reason="no")
        self.assertEqual(look(board([applied, refused])), Refused("no"))
        self.assertEqual(look(board([refused, applied])), Refused("no"))
        second = item(result="refused", reason="later")
        self.assertEqual(look(board([applied, refused, second])), Refused("no"))  # first refusal wins


class LookupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.empty = cr.read(board([]))

    def test_pending_within_ten_minutes_then_no_receipt(self) -> None:  # acceptance 3, 4
        self.assertEqual(self.empty.lookup(ID, T0, T0), Pending())
        self.assertEqual(self.empty.lookup(ID, T0 + cr.WAIT - 1, T0), Pending())
        self.assertEqual(self.empty.lookup(ID, T0 + cr.WAIT, T0), NoReceipt())
        self.assertEqual(self.empty.lookup(ID, T0 + cr.WAIT, T0).word, "no_receipt")
        self.assertEqual(cr.WAIT, conv_request.TTL)

    def test_a_receipt_decides_whatever_the_clock(self) -> None:  # acceptance 3
        receipts = cr.read(board([item()]))
        for now, requested in ((T0, T0), (T0 + 10 * cr.WAIT, T0), (None, None)):
            self.assertEqual(receipts.lookup(ID, now, requested), Applied())

    def test_unknown_request_time_is_no_receipt_never_applied(self) -> None:  # acceptance 4, fail-closed
        self.assertEqual(self.empty.lookup(ID, T0), NoReceipt())
        self.assertEqual(self.empty.lookup(ID, T0 - 1, T0), NoReceipt())  # request in the future
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(self.empty.lookup(ID, v, T0), NoReceipt()))
        each(self, HOSTILE_NUMBERS, lambda v: self.assertEqual(self.empty.lookup(ID, T0, v), NoReceipt()))
        self.assertEqual(self.empty.lookup(ID, float(T0), T0), NoReceipt())

    def test_bad_request_id_is_no_receipt(self) -> None:
        receipts = cr.read(board([item()]))
        for request_id in (ID.upper(), ID + "\n", None, 1, [ID], b"0" * 32):
            self.assertEqual(receipts.lookup(request_id, T0, T0), NoReceipt(), request_id)

    def test_results_are_frozen(self) -> None:
        with self.assertRaises(AttributeError):
            Refused("x").reason = "y"


class StaticTests(unittest.TestCase):
    def test_no_port_no_network_no_file(self) -> None:  # negative 4
        tree = ast.parse(SOURCE)
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module)
        self.assertEqual(modules, {"dataclasses", "json", "re"})
        calls = {node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
                 for node in ast.walk(tree) if isinstance(node, ast.Call)}
        for name in ("open", "read_text", "read_bytes", "urlopen", "connect", "__import__", "exec", "eval"):
            self.assertNotIn(name, calls)
        for word in ("jarvis", "socket", "http", "Path", "datetime", "heartbeat", "project_folders"):
            self.assertNotIn(word, SOURCE)


if __name__ == "__main__":
    unittest.main()
