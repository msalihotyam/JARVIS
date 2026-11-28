"""The conveyor board's QML contract, with an injected clock."""
import unittest
from collections import UserDict

from jarvis.face.board_view import to_face
from jarvis.face.port import clean
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

NOW = 1767225600  # 2026-01-01 00:00 UTC, Thursday
VALUES = {
    "updated": NOW - 120, "stale": True, "lanes_running": 2, "lanes_max": 4,
    "waiting_for_salih": 0, "ready_count": 3, "today_passed": 5,
    "usage_pct": 99.9, "plan_pct": 110, "projected_pct": 125.5, "reset_at": NOW + 3600,
    "lanes": [{"id": "L1", "doing": "inceleme", "since": NOW - 3700}],
    "queue_head": ["NEXT", "LATER"],
}
EXPECTED = {
    "state": "stale", "updatedLabel": "Eski veri · 2 dk önce", "lanesRunning": "2",
    "lanesMax": "4", "readyLabel": "hazır bekleyen 3 dilim", "waiting": "0", "usagePct": 99.9,
    "planPct": 100, "limitPct": 95, "usageLabel": "%99",
    "usageDetail": "plan çizgisi %110 · sıfırlanmada tahmin %125.5",
    "resetLabel": "sıfırlanma Prş 04:00 · 1 sa kaldı", "todayCount": "5", "todayDetail": "",
    "lanes": [{"id": "L1", "doing": "inceleme", "age": "1 sa 1 dk"}],
    "idleLabel": "2 hat boşta · sıradaki: NEXT", "plan": [], "summary": "",
}
EMPTY = dict.fromkeys(EXPECTED, "") | {
    "state": "unknown", "updatedLabel": "Veri yok", "usagePct": -1, "planPct": -1, "limitPct": 95,
    "lanes": [], "plan": [],
}
UNKNOWN_PATCHES = {
    "updated": {"state": "unknown", "updatedLabel": "Veri yok"},
    "stale": {"state": "ok", "updatedLabel": "Çalışıyor · 2 dk önce"},
    "lanes_running": {"lanesRunning": "", "idleLabel": "sıradaki: NEXT"},
    "lanes_max": {"lanesMax": "", "idleLabel": "sıradaki: NEXT"},
    "waiting_for_salih": {"waiting": ""},
    "ready_count": {"readyLabel": ""},
    "today_passed": {"todayCount": ""},
    "usage_pct": {"usagePct": -1, "usageLabel": ""},
    "plan_pct": {"planPct": -1, "usageDetail": "sıfırlanmada tahmin %125.5"},
    "projected_pct": {"usageDetail": "plan çizgisi %110"},
    "reset_at": {"resetLabel": ""},
    "lanes": {"lanes": []},
    "queue_head": {"idleLabel": "2 hat boşta"},
}


class _Text(str):
    pass


class BoardViewTests(unittest.TestCase):
    def test_full_contract(self):
        self.assertEqual(to_face(UserDict(VALUES), NOW), EXPECTED)
        self.assertEqual(to_face(VALUES, NOW, tz=0), EXPECTED | {"resetLabel": "sıfırlanma Prş 01:00 · 1 sa kaldı"})
        self.assertEqual(to_face(VALUES | {"usage_pct": 200, "reset_at": NOW}, NOW),
                         EXPECTED | {"usagePct": 100, "usageLabel": "%200",
                                     "resetLabel": "sıfırlanma Prş 03:00 · süresi doldu"})

    def test_state_thresholds(self):
        for offset, state, label in (
            (-901, "stale", "Eski veri · 15 dk önce"),
            (-900, "ok", "Çalışıyor · 15 dk önce"),
            (60, "ok", "Çalışıyor · az önce"),
            (61, "stale", clean("Eski veri · ", newlines=False)),
        ):
            with self.subTest(offset=offset):
                self.assertEqual(to_face({"updated": NOW + offset, "stale": False}, NOW),
                                 EMPTY | {"state": state, "updatedLabel": label})

    def test_wrong_shape_only_changes_its_own_fields(self):
        long_text = "x" * (1024 * 1024)
        bad_values = (None, -1, {}, [[1]], long_text, _Text("L1"))
        common_numbers = tuple(v for v in HOSTILE_NUMBERS if type(v) is not bool and v != 0)
        for field, patch in UNKNOWN_PATCHES.items():
            with self.subTest(field=field):
                missing = {key: value for key, value in VALUES.items() if key != field}
                self.assertEqual(to_face(missing, NOW), EXPECTED | patch)
                invalid = bad_values + common_numbers + (() if field == "stale" else (True, False))
                each(self, invalid, lambda value: self.assertEqual(
                    to_face(VALUES | {field: value}, NOW), EXPECTED | patch))
                if field in {"lanes", "queue_head"}:
                    nested = [{"id": long_text}] if field == "lanes" else [long_text]
                    self.assertEqual(to_face(VALUES | {field: nested}, NOW), EXPECTED | patch)

    def test_empty_or_non_mapping_has_full_shape(self):
        each(self, ({}, UserDict(), None, False, 1, "values", [VALUES]),
             lambda value: self.assertEqual(to_face(value, NOW), EMPTY))

    def test_running_at_or_above_capacity_has_no_idle_count(self):
        for count in (4, 6):
            with self.subTest(count=count):
                self.assertEqual(to_face(VALUES | {"lanes_running": count}, NOW),
                                 EXPECTED | {"lanesRunning": str(count), "idleLabel": "sıradaki: NEXT"})

    def test_lanes_skip_unusable_ids_and_cap_emitted_rows(self):
        lanes = [None, {"id": _Text("L")}, {"id": "\x00 \n"}]
        lanes += [{"id": f"L{i}", "doing": False, "since": NOW + 1} for i in range(100)]
        self.assertEqual(to_face({"lanes": lanes}, NOW)["lanes"],
                         [{"id": f"L{i}", "doing": "", "age": ""} for i in range(8)])

    def test_display_text_is_cleaned_and_bounded(self):
        for text in (*HOSTILE_TEXT, "x\ny\t" + "z" * 80):
            with self.subTest(text=repr(text)[:80]):
                result = to_face({"queue_head": [text], "lanes": [{"id": "L", "doing": text}, {"id": text}]}, NOW)
                # The corpus includes an oversized value in addition to the control characters.
                short = text if len(text) <= 4000 else ""
                label = clean(short, 40, newlines=False)
                self.assertEqual(result["idleLabel"], f"sıradaki: {label}" if label.strip() else "")
                self.assertEqual(result["lanes"][0], {"id": "L", "doing": clean(short, 60, newlines=False), "age": ""})
                self.assertEqual(result["lanes"][1:], [{"id": label, "doing": "", "age": ""}] if label.strip() else [])

    def test_same_input_and_clock_produce_same_output(self):
        self.assertEqual(to_face(VALUES, NOW), to_face(VALUES, NOW))
        self.assertEqual(to_face(VALUES, NOW), EXPECTED)
