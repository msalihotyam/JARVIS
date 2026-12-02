"""FACEROWFAILED1: a reply that failed becomes a Row with failed True, end to end."""
from __future__ import annotations

import ast
import json
import unittest
from pathlib import Path

from jarvis.face import port, wire
from jarvis.face import local_service as ls
from tests.adversarial import each

ROOT = Path(__file__).resolve().parents[1]


class IntOne(int):
    pass


class Truthy:
    def __eq__(self, other):
        return True

    def __bool__(self):
        return True

    __hash__ = object.__hash__


NOT_BOOL = (None, 1, 0, "true", "", [], [True], {}, IntOne(1), Truthy())
JSON_NOT_BOOL = (None, 1, 0, "true", "", [], [True], {}, {"failed": True})


def entry(ident, who="jarvis", **extra):
    return {"id": ident, "kind": "text", "who": who, "text": "t" + str(ident), **extra}


def view(entries):
    return port.present(entries, {"ring": "idle"}, None, port.MODES[0], "large")


def mutated(body, value):
    data = json.loads(body)
    data["view"]["rows"][0]["failed"] = value
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


class PresentFailedTests(unittest.TestCase):
    def test_row_failed_defaults_false(self) -> None:
        row = port.Row(1, "text", "JARVIS", "", "x", "")
        self.assertIs(row.failed, False)
        self.assertEqual(port.Row.__slots__[-1], "failed")

    def test_only_real_true_is_failed(self) -> None:
        got = view([entry(1, failed=True), entry(2, failed=False), entry(3)])
        self.assertEqual([r.failed for r in got.rows], [True, False, False])

    def test_bool_cannot_be_subclassed(self) -> None:
        with self.assertRaises(TypeError):
            type("B", (bool,), {})

    def test_non_bool_failed_presents_false(self) -> None:
        def check(value):
            got = view([entry(1, failed=value)])
            self.assertIsInstance(got, port.ViewModel)
            self.assertIs(got.rows[0].failed, False)
            self.assertEqual(got.rows[0], view([entry(1)]).rows[0])

        each(self, NOT_BOOL, check)

    def test_kinds_unchanged_and_checks_kept(self) -> None:
        self.assertNotIn("failed", port.KINDS)
        got = view([{"id": 1, "kind": "html", "who": "jarvis", "text": "x", "failed": True}])
        self.assertEqual((got.rows[0].kind, got.rows[0].failed), ("unsupported", False))


class WireFailedTests(unittest.TestCase):
    def setUp(self) -> None:
        self.view = view([entry(1, "salih"), entry(2, failed=True), entry(3)])

    def test_round_trip_keeps_failed_and_every_field(self) -> None:
        out = wire.encode_view("b", 1, self.view)
        boot, version, back = wire.decode_view(out)
        self.assertEqual((boot, version, back), ("b", 1, self.view))
        for a, b in zip(back.rows, self.view.rows):
            self.assertEqual({n: getattr(a, n) for n in port.Row.__slots__},
                             {n: getattr(b, n) for n in port.Row.__slots__})
        self.assertEqual([r.failed for r in back.rows], [False, True, False])

    def test_failed_written_only_when_true(self) -> None:
        rows = json.loads(wire.encode_view("b", 1, self.view))["view"]["rows"]
        self.assertEqual(["failed" in r for r in rows], [False, True, False])
        self.assertIs(rows[1]["failed"], True)

    def test_old_shape_rows_decode_false(self) -> None:
        plain = view([entry(1), entry(2)])
        out = wire.encode_view("b", 1, plain)
        self.assertNotIn(b'"failed"', out)
        rows = wire.decode_view(out)[2].rows
        self.assertEqual([r.failed for r in rows], [False, False])

    def test_non_bool_failed_decodes_false(self) -> None:
        out = wire.encode_view("b", 1, self.view)

        def check(value):
            got = wire.decode_view(mutated(out, value))
            self.assertIs(got[2].rows[0].failed, False)

        each(self, JSON_NOT_BOOL, check)
        self.assertIs(wire.decode_view(mutated(out, True))[2].rows[0].failed, True)

    def test_encode_refuses_non_bool_failed(self) -> None:
        def check(value):
            row = port.Row(1, "text", "JARVIS", "", "x", "", failed=value)
            bad = port.ViewModel((row,), "idle", "", port.MODES[0], "large")
            with self.assertRaises(wire.WireError):
                wire.encode_view("b", 1, bad)

        each(self, NOT_BOOL, check)


class LocalServiceFailedTests(unittest.TestCase):
    MODEL = {"held": [], "turns": [
        {"id": "a", "kind": "text", "text": "q1", "state": "reply", "reply": "r1"},
        {"id": "b", "kind": "text", "text": "q2", "state": "failed", "reply": "Yanıt alınamadı"},
        {"id": "c", "kind": "text", "text": "q3", "state": "reply", "reply": "r3"},
        {"id": "d", "kind": "text", "text": "q4", "state": "pending", "reply": None},
        {"id": "e", "kind": "refused", "text": "x", "state": "refused", "reply": "x"},
    ]}

    def test_exactly_the_failed_reply_row_is_failed(self) -> None:
        entries = ls._entries(self.MODEL)
        self.assertEqual([e["id"] for e in entries if e.get("failed")], ["reply:b"])
        rows = view(entries).rows
        self.assertEqual([r.entry_id for r in rows if r.failed], ["reply:b"])
        self.assertEqual(sum(r.failed for r in rows), 1)
        self.assertEqual(len(rows), len(entries))


class PortImportTests(unittest.TestCase):
    def test_port_imports_unchanged(self) -> None:
        tree = ast.parse((ROOT / "jarvis" / "face" / "port.py").read_text(encoding="utf-8"))
        found = sorted(
            (n.module or "", tuple(a.name for a in n.names)) if isinstance(n, ast.ImportFrom)
            else ("", tuple(a.name for a in n.names))
            for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))
        )
        self.assertEqual(found, [("__future__", ("annotations",)), ("jarvis.face", ("pane_values",))])


if __name__ == "__main__":
    unittest.main()
