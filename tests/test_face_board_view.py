"""The conveyor board's QML contract, with an injected clock."""
import unittest
from collections import UserDict

from jarvis.face.board_view import controls, to_face
from jarvis.face.port import clean
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_TEXT, each

NOW = 1767225600  # 2026-01-01 00:00 UTC, Thursday
VALUES = {
    "updated": NOW - 120, "stale": True, "lanes_running": 2, "lanes_max": 4,
    "waiting_for_salih": 0, "ready_count": 3, "today_passed": 5,
    "usage_pct": 99.9, "plan_pct": 110, "projected_pct": 125.5, "reset_at": NOW + 3600,
    "lanes": [{"id": "L1", "title": "Dilim", "model": "opus", "effort": "high", "doing": "inceleme",
               "since": NOW - 3700}],
    "queue_head": ["NEXT", "LATER"],
}
EXPECTED = {
    "state": "stale", "updatedLabel": "Eski veri · 2 dk önce", "lanesRunning": "2",
    "lanesMax": "4", "readyLabel": "hazır bekleyen 3 dilim", "waiting": "", "usagePct": 99.9,
    "planPct": 100, "limitPct": 95, "usageLabel": "%99",
    "usageDetail": "plan çizgisi %110 · sıfırlanmada tahmin %125.5",
    "resetLabel": "sıfırlanma Prş 04:00 · 1 sa kaldı", "todayCount": "5", "todayDetail": "",
    "lanes": [{"id": "L1", "title": "Dilim", "model": "opus / high", "doing": "inceleme", "age": "1 sa 1 dk"}],
    "idleLabel": "2 hat boşta · sıradaki: NEXT", "staleMark": "", "readError": "", "conveyorLabel": "",
    "queue": [], "plan": [], "summary": "",
}
EMPTY = dict.fromkeys(EXPECTED, "") | {
    "state": "unknown", "updatedLabel": "Veri yok", "usagePct": -1, "planPct": -1, "limitPct": 95,
    "lanes": [], "queue": [], "plan": [],
}
UNKNOWN_LANE = {"title": "bilinmiyor", "model": "bilinmiyor"}
UNKNOWN_ROW = UNKNOWN_LANE | {"doing": "bilinmiyor", "age": "bilinmiyor"}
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
                                 EMPTY | {"state": state, "updatedLabel": label,
                                          "staleMark": "pano eski" if offset < -300 else ""})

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
                         [{"id": f"L{i}"} | UNKNOWN_ROW for i in range(12)])

    def lane_ids(self, count):
        return [row["id"] for row in to_face({"lanes": [{"id": f"L{i}"} for i in range(count)]}, NOW)["lanes"]]

    def test_twelve_lanes_give_twelve_rows(self):
        self.assertEqual(self.lane_ids(12), [f"L{i}" for i in range(12)])

    def test_neg_a_thirteenth_lane_is_left_out(self):
        self.assertEqual(self.lane_ids(13), [f"L{i}" for i in range(12)])

    def test_display_text_is_cleaned_and_bounded(self):
        for text in (*HOSTILE_TEXT, "x\ny\t" + "z" * 80):
            with self.subTest(text=repr(text)[:80]):
                result = to_face({"queue_head": [text], "lanes": [{"id": "L", "doing": text}, {"id": text}]}, NOW)
                # The corpus includes an oversized value in addition to the control characters.
                short = text if len(text) <= 4000 else ""
                label = clean(short, 40, newlines=False)
                self.assertEqual(result["idleLabel"], f"sıradaki: {label}" if label.strip() else "")
                self.assertEqual(result["lanes"][0],
                                 {"id": "L"} | UNKNOWN_ROW | ({"doing": clean(short, 60, newlines=False)}
                                                           if clean(short, 60, newlines=False).strip() else {}))
                self.assertEqual(result["lanes"][1:],
                                 [{"id": label} | UNKNOWN_ROW] if label.strip() else [])
                self.assertEqual(to_face({"queue_rows": [{"title": text}]}, NOW)["queue"][0]["title"],
                                 clean(short, 60, newlines=False) if clean(short, 60, newlines=False).strip()
                                 else "bilinmiyor")

    def test_null_doing_and_since_show_bilinmiyor(self):   # FACECONVROWS1CFIX F2
        for lane in ({"id": "L"}, {"id": "L", "doing": None, "since": None}, {"id": "L", "doing": " \n", "since": -1}):
            with self.subTest(lane=lane):
                self.assertEqual(to_face({"lanes": [lane]}, NOW)["lanes"], [{"id": "L"} | UNKNOWN_ROW])
        lane = {"id": "L", "doing": "koşuyor", "since": NOW - 60}
        self.assertEqual(to_face({"lanes": [lane]}, None)["lanes"][0]["age"], "bilinmiyor")
        self.assertEqual(to_face({"lanes": [lane]}, NOW)["lanes"][0] | {}, {"id": "L", "doing": "koşuyor", "age": "1 dk"}
                         | UNKNOWN_LANE)

    def test_stale_mark_after_five_minutes(self):
        for age, mark in ((300, ""), (301, "pano eski")):
            with self.subTest(age=age):
                self.assertEqual(to_face({"updated": NOW - age}, NOW)["staleMark"], mark)
        self.assertEqual(to_face({"updated": NOW - 900}, None)["staleMark"], "")

    def test_queue_rows_and_conveyor_state(self):
        rows = [{"title": "Sonraki", "state": "waiting", "wait_on": ["L1", None], "why": "x"},
                {"why": "çakışma", "state": "odd", "extra": "yok sayılır"}, None, [1], {"state": "ready"}]
        result = to_face({"alive": False, "paused": True, "band": "B2", "error": "kırık", "queue_rows": rows}, NOW)
        self.assertEqual(result["conveyorLabel"], "durmuş · duraklatıldı · bant B2 · hata: kırık")
        self.assertEqual(result["queue"], [
            {"title": "Sonraki", "state": "bekliyor", "wait": "bekliyor: L1"},
            {"title": "bilinmiyor", "state": "bilinmiyor", "wait": "çakışma"},
            {"title": "bilinmiyor", "state": "hazır", "wait": ""},
        ])
        self.assertEqual(to_face({"alive": True, "paused": False}, NOW)["conveyorLabel"], "canlı")
        self.assertEqual(len(to_face({"queue_rows": [{}] * 20}, NOW)["queue"]), 8)
        each(self, (None, 1, "x", [None], [[1]], {}, True),
             lambda value: self.assertEqual(to_face({"queue_rows": value}, NOW)["queue"], []))

    def test_unreadable_and_waiting_are_never_counts(self):
        self.assertEqual(to_face({"unreadable": True}, NOW)["readError"], "pano okunamadı")
        each(self, (1, "true", None, False),
             lambda value: self.assertEqual(to_face({"unreadable": value}, NOW)["readError"], ""))
        self.assertEqual(to_face(VALUES | {"waiting_for_salih": 10}, NOW)["waiting"], "")

    def test_same_input_and_clock_produce_same_output(self):
        self.assertEqual(to_face(VALUES, NOW), to_face(VALUES, NOW))
        self.assertEqual(to_face(VALUES, NOW), EXPECTED)


FRESH = {"updated": NOW - 60, "paused": True, "lanes_max": 2}
REQUESTS = ({"id": "r1", "action": "pause", "slice": "", "created": NOW - 5},
            {"id": "r2", "action": "drop", "slice": "S1", "created": NOW - 5})


class BoardControlsFreshnessTests(unittest.TestCase):
    """BOARDVIEWFIX1 F2: the buttons are enabled only on a fresh board stamp; text is unchanged."""

    def setUp(self):
        self.enabled = controls(FRESH, NOW, REQUESTS)
        self.assertIs(self.enabled["controls"], True)
        self.disabled = self.enabled | {"controls": False}

    def test_missing_or_unusable_stamp_disables_only_the_buttons(self):
        missing = {key: value for key, value in FRESH.items() if key != "updated"}
        self.assertEqual(controls(missing, NOW, REQUESTS), self.disabled)
        each(self, HOSTILE_NUMBERS + (None, "x", str(NOW), [NOW], {}, -1, NOW + 0.5j, 4102444801),
             lambda value: self.assertEqual(controls(FRESH | {"updated": value}, NOW, REQUESTS), self.disabled))

    def test_unusable_clock_disables_only_the_buttons(self):
        each(self, (None, True, float("nan"), float("inf"), -1, "1767225600", 4102444801),
             lambda now: self.assertIs(controls(FRESH, now)["controls"], False))
        self.assertIs(controls(FRESH, float(NOW))["controls"], True)

    def test_buttons_follow_the_pane_staleness_text(self):
        for offset in (-901, -900, -301, -300, -1, 0, 60, 61):
            with self.subTest(offset=offset):
                values = FRESH | {"updated": NOW + offset}
                face = to_face(values, NOW)
                self.assertIs(controls(values, NOW)["controls"],
                              face["state"] == "ok" and face["staleMark"] == "")
                self.assertIs(controls(values, NOW)["controls"], -300 <= offset <= 60)
        self.assertEqual(controls(FRESH | {"stale": True}, NOW, REQUESTS), self.disabled)
        self.assertIs(controls(FRESH | {"stale": 1}, NOW)["controls"], True)

    def test_pane_text_does_not_depend_on_the_buttons(self):
        for values in (FRESH, FRESH | {"updated": NOW - 301}, {"paused": True}):
            with self.subTest(values=values):
                before = to_face(values, NOW)
                controls(values, NOW, REQUESTS)
                self.assertEqual(to_face(values, NOW), before)

    def test_concurrent_callers_see_the_same_strip(self):
        from concurrent.futures import ThreadPoolExecutor
        cases = [(FRESH, REQUESTS), (FRESH | {"updated": NOW - 301}, REQUESTS[:1]), (FRESH, ())] * 20
        with ThreadPoolExecutor(8) as pool:
            got = list(pool.map(lambda case: controls(case[0], NOW, case[1]), cases))
        self.assertEqual(got, [controls(values, NOW, requests) for values, requests in cases])

    def test_nine_lanes_keep_both_buttons(self):
        for lanes in (8, 9, 10, 11):
            with self.subTest(lanes=lanes):
                strip = controls(FRESH | {"lanes_max": lanes}, NOW)
                self.assertEqual((strip["lanesUp"], strip["lanesDown"]), (lanes + 1, lanes - 1))

    def test_twelve_lanes_have_no_up_button(self):
        strip = controls(FRESH | {"lanes_max": 12}, NOW)
        self.assertEqual((strip["lanesUp"], strip["lanesDown"]), (-1, 11))
        strip = controls(FRESH | {"lanes_max": 0}, NOW)
        self.assertEqual((strip["lanesUp"], strip["lanesDown"]), (1, -1))
        for odd in (13, -1, True, False, 9.0, "9", None):
            with self.subTest(odd=odd):
                strip = controls(FRESH | {"lanes_max": odd}, NOW)
                self.assertEqual((strip["lanesUp"], strip["lanesDown"]), (-1, -1))
