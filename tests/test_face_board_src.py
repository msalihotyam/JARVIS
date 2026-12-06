"""FACEBOARDSRC1: plain board values for the conveyor pane, taken from board.read only (fixtures, injected clock)."""
from __future__ import annotations

import ast
import dataclasses
import json
import re
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from jarvis.face import board, board_src, board_view, pane_values
from tests.adversarial import HOSTILE_NUMBERS, HOSTILE_PATH_PARTS, HOSTILE_TEXT, each

SOURCE = Path(board_src.__file__)
FIXTURES = Path(__file__).resolve().parent / "fixtures"
NOW = datetime.fromisoformat("2026-11-27T00:35:00+03:00")
UPDATED = datetime.fromisoformat("2026-11-27T00:30:01+03:00")
RESET = datetime.fromisoformat("2026-12-03T22:00:00+03:00")
KEYS = {"lanes_running", "lanes_max", "ready_count", "today_passed", "usage_pct", "plan_pct",
        "projected_pct", "reset_at", "updated", "stale", "lanes", "queue_head",
        "queue_rows", "paused", "alive", "band", "error", "unreadable"}
FULL = board.Board(lanes_running=2, lanes_max=8, usage_pct=63, plan_pct=60.0, reset_at=RESET,
                   projected_pct=105.5, today_finished=9, today_passed=7,
                   lanes=(board.Lane("A1", "Örnek iş", "Kontrol"), board.Lane("A2", "Örnek iki", "Hazırlık")),
                   queue_head=("Sonraki iş", None), updated=UPDATED, stale=False,
                   queue=(board.Queued("Sonraki iş"), board.Queued(None)), paused=False, alive=True,
                   band="normal", error="örnek hata")
FULL_VALUES = {"lanes_running": 2, "lanes_max": 8, "today_passed": 7, "usage_pct": 63,
               "plan_pct": 60.0, "projected_pct": 105.5, "reset_at": RESET.timestamp(), "updated": UPDATED.timestamp(),
               "stale": False, "lanes": [{"id": "A1", "title": "Örnek iş", "doing": "Kontrol"},
                         {"id": "A2", "title": "Örnek iki", "doing": "Hazırlık"}],
               "queue_head": ["Sonraki iş", None],
               "queue_rows": [{"title": "Sonraki iş"}, {}], "paused": False, "alive": True, "band": "normal",
               "error": "örnek hata"}
GOOD = {"v": 1, "updated": "2026-11-27T00:30:01+03:00", "conveyor": {"lanes_max": 8, "paused": False, "alive": True,
                                                                   "band": "normal", "error": "örnek hata"},
        "usage": {"pct": 63, "plan_pct": 60.0, "reset_at": "2026-12-03T22:00:00+03:00", "projected_pct_at_reset": 105.5},
        "lanes": [{"id": "A1", "title": "Örnek iş", "activity": "Kontrol"},
                  {"id": "A2", "title": "Örnek iki", "activity": "Hazırlık"}],
        "queue": [{"title": "Sonraki iş"}],
        "attention": [{"id": "A3", "reason": "Örnek karar", "since": "2026-11-27T00:00:00+03:00"}],
        "today": {"finished": 9, "passed": 7}}

_SEEN: list[str] = []
_RECORD = [False]


def _audit(event: str, args: tuple) -> None:
    if not _RECORD[0]:
        return
    if event == "open" and ("jarvis.db" in str(args[0]) or re.search(r"[wax+]", str(args[1] or ""))):
        _SEEN.append(f"open {args[0]} {args[1]}")
    elif event.split(".")[0] in ("socket", "sqlite3", "subprocess", "urllib", "http", "winreg") or event in (
            "os.mkdir", "os.rmdir", "os.remove", "os.rename", "os.replace", "os.truncate", "os.chmod", "os.link",
            "os.symlink", "os.utime", "os.system", "os.startfile", "shutil.rmtree", "msvcrt.locking"):
        _SEEN.append(event)


sys.addaudithook(_audit)


class Clock:
    def __init__(self, now: object = NOW) -> None:
        self.now, self.calls = now, 0

    def __call__(self) -> object:
        self.calls += 1
        return self.now


class Watched(unittest.TestCase):
    def watch(self, call):
        _SEEN.clear()
        _RECORD[0] = True
        try:
            return call()
        finally:
            _RECORD[0] = False
            self.assertEqual(_SEEN, [], "a write, lock, network or process event")


class ValuesTests(Watched):
    def test_a2_full_board_maps_to_the_board_view_keys_only(self) -> None:
        result = board_src.values(FULL)
        self.assertEqual(result, FULL_VALUES)
        self.assertLessEqual(result.keys(), KEYS)

    def test_n2_full_shape_and_types_match_board_view_input(self) -> None:
        result = board_src.values(FULL)
        self.assertEqual(KEYS - result.keys(), {"ready_count", "unreadable"})  # no board source
        self.assertNotIn("waiting_for_salih", result)  # K41: no source
        for key in ("lanes_running", "lanes_max", "today_passed"):
            self.assertIs(type(result[key]), int, key)
        for key in ("usage_pct", "plan_pct", "projected_pct"):
            self.assertIn(type(result[key]), (int, float), key)
            self.assertTrue(0 <= result[key] <= 200, key)
        for key in ("reset_at", "updated"):
            self.assertIs(type(result[key]), float, key)
        self.assertIs(type(result["stale"]), bool)
        self.assertIs(type(result["lanes"]), list)
        self.assertIs(type(result["queue_head"]), list)
        for lane in result["lanes"]:
            self.assertIs(type(lane), dict)
            self.assertLessEqual(lane.keys(), {"id", "title", "model", "effort", "doing", "since"})
            self.assertNotIn("since", lane)  # board.Lane has no start time
        face = board_view.to_face(result, NOW.timestamp())
        self.assertEqual((face["state"], face["lanesRunning"], face["lanesMax"], face["waiting"], face["todayCount"]),
                         ("ok", "2", "8", "", "7"))
        self.assertEqual([(r["id"], r["doing"]) for r in face["lanes"]], [("A1", "Kontrol"), ("A2", "Hazırlık")])
        self.assertIn("sıradaki: Sonraki iş", face["idleLabel"])
        self.assertTrue(face["resetLabel"])

    def test_n1_empty_board_gives_only_stale(self) -> None:
        self.assertEqual(board_src.values(board.Board()), {"stale": True})

    def test_n1_each_missing_source_field_drops_only_its_key(self) -> None:
        emitted = {f.name: f.name for f in dataclasses.fields(board.Board)}
        emitted["today_finished"] = None  # not a board_view key
        emitted["waiting_for_salih"] = None  # K41: never emitted
        emitted["queue"] = "queue_rows"
        emitted["control_receipts"] = None  # FULL carries none: emitted only when present (K41)
        for field in dataclasses.fields(board.Board):
            if field.name == "stale":
                continue
            with self.subTest(field=field.name):
                result = board_src.values(dataclasses.replace(FULL, **{field.name: None}))
                expected = dict(FULL_VALUES)
                if emitted[field.name] is not None:
                    del expected[emitted[field.name]]
                self.assertEqual(result, expected)

    def test_n1_lane_without_id_or_doing_keeps_its_row_without_that_key(self) -> None:
        lanes = (board.Lane(None, "t", "Kontrol"), board.Lane("A2", "t", None), board.Lane(None, None, None))
        result = board_src.values(dataclasses.replace(FULL, lanes=lanes, queue_head=()))
        self.assertEqual(result["lanes"], [{"title": "t", "doing": "Kontrol"}, {"id": "A2", "title": "t"}, {}])
        self.assertEqual(result["queue_head"], [])
        self.assertEqual(board_src.values(dataclasses.replace(FULL, lanes=()))["lanes"], [])

    def test_a4_times_are_epoch_seconds_and_unconvertible_times_are_left_out(self) -> None:
        result = board_src.values(FULL)
        self.assertEqual(result["updated"], 1795728601.0)
        self.assertEqual(result["reset_at"], RESET.timestamp())

        class Broken:
            def timestamp(self):
                raise OverflowError

        each(self, (Broken(), "2026-11-27T00:30:01+03:00", 1795728601.0, object()) + HOSTILE_NUMBERS,
             lambda value: self.assertNotIn("updated", board_src.values(dataclasses.replace(FULL, updated=value))))

    def test_a5_hostile_inputs_never_raise_or_write(self) -> None:
        class Exploding:
            def __getattr__(self, name):
                raise RecursionError(name)

        def check(value: object) -> None:
            result = self.watch(lambda: board_src.values(value))
            self.assertIs(type(result), dict)
            self.assertLessEqual(result.keys(), KEYS)
        each(self, (None, object(), Exploding(), {}, [], FULL_VALUES) + HOSTILE_NUMBERS + HOSTILE_TEXT[:5], check)
        self.assertEqual(board_src.values(Exploding()), {})
        each(self, HOSTILE_NUMBERS, lambda value: self.watch(
            lambda: board_src.values(dataclasses.replace(FULL, lanes=(value, Exploding()), queue_head=(value,)))))


class LoaderTests(Watched):
    def setUp(self) -> None:
        # Inside tests/ so board.read's resolve check sees no 8.3 TEMP name.
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory(dir=FIXTURES)))
        self.pano = self.scratch / "build" / "pano"
        self.pano.mkdir(parents=True)
        self.path = self.pano / "conveyor_board.json"
        self.path.write_text(json.dumps(GOOD), encoding="utf-8")

    def test_a1_loader_returns_a_no_arg_callable_that_reads_through_board_read(self) -> None:
        clock = Clock()
        load = board_src.loader(self.path, clock, pano_dir=self.pano)
        self.assertTrue(callable(load))
        self.assertEqual(clock.calls, 0)
        result = self.watch(load)
        self.assertEqual(result, board_src.values(board.read(self.path, NOW, pano_dir=self.pano)))
        expected = dict(FULL_VALUES, queue_head=["Sonraki iş"], queue_rows=[{"title": "Sonraki iş"}])
        self.assertEqual(result, expected)
        self.watch(load)
        self.assertEqual(clock.calls, 2)  # a fresh time on every call

    def test_broken_json_after_a_good_read_keeps_the_last_view_marked_unreadable(self) -> None:
        load = board_src.loader(self.path, Clock(), pano_dir=self.pano)
        good = load()
        self.assertNotIn("unreadable", good)
        for raw in (b"{", b"\xff", b"x" * (board.MAX_BYTES + 1)):
            with self.subTest(raw=raw[:4]):
                self.path.write_bytes(raw)
                self.assertEqual(self.watch(load), {**good, "unreadable": True})
        self.assertEqual(board_src.loader(self.path, Clock(), pano_dir=self.pano)(), {"stale": True})
        self.path.write_text(json.dumps(dict(GOOD, extra={"x": 1}, out_now=[1])), encoding="utf-8")
        self.assertEqual(load(), good)  # unknown fields are ignored

    def test_a1_the_clock_decides_stale_on_each_call(self) -> None:
        clock = Clock()
        load = board_src.loader(self.path, clock, pano_dir=self.pano)
        self.assertIs(load()["stale"], False)
        clock.now = datetime.fromisoformat("2026-11-28T00:35:00+03:00")
        self.assertIs(load()["stale"], True)

    def test_a5_missing_file_bad_clock_and_hostile_paths_give_stale_only(self) -> None:
        self.assertEqual(board_src.loader(self.pano / "none.json", Clock(), pano_dir=self.pano)(), {"stale": True})
        self.assertEqual(board_src.loader(self.path, Clock(), pano_dir=self.scratch / "x")(), {"stale": True})

        def raising():
            raise RecursionError

        def clock_check(clock: object) -> None:
            result = self.watch(board_src.loader(self.path, clock, pano_dir=self.pano))
            self.assertIs(result["stale"], True)
            self.assertEqual(result["lanes_max"], 8)
        each(self, (raising, lambda: None, lambda: "2026-11-27", lambda: 1795728901.0) +
             tuple((lambda v=v: v) for v in HOSTILE_NUMBERS), clock_check)
        self.assertIs(self.watch(board_src.loader(self.path, None, pano_dir=self.pano))["stale"], True)

        local = tuple(p for p in HOSTILE_PATH_PARTS if not p.startswith(("\\\\", "//")))  # no UNC / network path
        each(self, local, lambda part: self.assertEqual(
            self.watch(board_src.loader(self.pano / part, Clock(), pano_dir=self.pano)), {"stale": True}))

    def test_loader_through_pane_values_to_face_incl_unreadable(self) -> None:  # FACECONVROWS1CFIX F1
        load = board_src.loader(self.path, Clock(), pano_dir=self.pano)
        good = self.watch(load)
        self.assertEqual(pane_values.board(good), good)  # every key the loader emits survives the port
        face = board_view.to_face(pane_values.board(good), NOW.timestamp())
        self.assertEqual(face["lanes"], [
            {"id": "A1", "title": "Örnek iş", "model": "bilinmiyor", "doing": "Kontrol", "age": "bilinmiyor"},
            {"id": "A2", "title": "Örnek iki", "model": "bilinmiyor", "doing": "Hazırlık", "age": "bilinmiyor"}])
        self.assertEqual(face["queue"], [{"title": "Sonraki iş", "state": "bilinmiyor", "wait": ""}])
        self.assertEqual(face["conveyorLabel"], "canlı · bant normal · hata: örnek hata")
        self.assertEqual(face["readError"], "")
        self.path.write_bytes(b"{")
        broken = board_view.to_face(pane_values.board(self.watch(load)), NOW.timestamp())
        self.assertEqual(broken["readError"], "pano okunamadı")
        self.assertEqual(broken["lanes"], face["lanes"])
        self.assertEqual(broken["queue"], face["queue"])

    def write_ids(self) -> None:
        self.path.write_text(json.dumps(dict(GOOD, queue=[{"title": "Sonraki iş", "id": "S-1"},
                                                                        {"title": "İkinci", "id": "../x"}],
                                             control_receipts=[RECEIPT, dict(RECEIPT, action="odd")])),
                             encoding="utf-8")

    def test_boardids1_slice_id_and_receipts_are_forwarded_and_survive_the_port(self) -> None:
        self.write_ids()
        good = self.watch(board_src.loader(self.path, Clock(), pano_dir=self.pano))
        self.assertEqual(good["queue_rows"], [{"title": "Sonraki iş", "id": "S-1"}, {"title": "İkinci"}])
        self.assertEqual(good["control_receipts"], [RECEIPT])
        self.assertEqual(pane_values.board(good), good)
        self.assertTrue(pane_values.is_canonical_board(good))

    def test_boardids1_board_reader_rules_equal_the_pane_rules(self) -> None:
        for name in ("_SLICE_ID", "_RECEIPT_ID", "_AT"):
            self.assertEqual(getattr(board, name).pattern, getattr(pane_values, name).pattern)
        for name in ("_ACTIONS", "_RESULTS", "_MAX_REASON", "_MAX_RECEIPTS", "_DAYS"):
            self.assertEqual(getattr(board, name), getattr(pane_values, name))
        samples = [RECEIPT, dict(RECEIPT, action="odd"), dict(RECEIPT, result="ok"), dict(RECEIPT, at=1),
                   dict(RECEIPT, at=True), dict(RECEIPT, at="2026-02-30T10:00:00Z"), dict(RECEIPT, id="0" * 31),
                   dict(RECEIPT, reason="x" * 81), dict(RECEIPT, reason="ok"), dict(RECEIPT, extra=1), 7]
        self.assertEqual(list(board._receipts(samples)), pane_values.receipts(samples))
        for hostile in HOSTILE_TEXT:
            items = [dict(RECEIPT, reason=hostile), dict(RECEIPT, at=hostile)]
            self.assertEqual(list(board._receipts(items)), pane_values.receipts(items))

    def test_two_loaders_on_one_file_render_the_same_board(self) -> None:  # CK10: Predator local, Nitro remote
        self.write_ids()
        local = board_src.loader(self.path, Clock(), pano_dir=self.pano)
        remote = board_src.loader(self.path, Clock(), pano_dir=self.pano)
        first, second = local(), remote()
        self.assertEqual(first, second)
        self.assertEqual(board_view.to_face(pane_values.board(first), NOW.timestamp()),
                         board_view.to_face(pane_values.board(second), NOW.timestamp()))


SINCE = 1795728601.0
RAW = {"stale": False, "paused": True, "alive": False, "unreadable": True, "band": "b" * 40, "error": "e" * 100,
       "lanes": [{"id": "A1", "doing": "iş", "title": "t" * 400, "model": "opus", "effort": "high", "since": SINCE}],
       "queue_rows": [{"title": "Q", "why": "w" * 400, "state": "waiting", "wait_on": ["A1", "A2", "A3"]},
                      {"state": "ready"}, {}]}
RECEIPT = {"id": "0123456789abcdef0123456789abcdef", "action": "hold_slice", "result": "applied", "reason": None,
           "at": "2026-12-06T10:00:00Z"}


class PaneValuesBoardTests(unittest.TestCase):
    """FACECONVROWS1CFIX F1: pane_values.board keeps each new key only when valid."""

    def board(self, **patch):
        return pane_values.board(RAW | patch)

    def lane(self, **patch):
        return self.board(lanes=[{"id": "A1"} | patch])["lanes"][0]

    def row(self, **patch):
        return self.board(queue_rows=[{"title": "Q"} | patch])["queue_rows"][0]

    def test_every_new_key_passes_through_and_reaches_the_view(self) -> None:
        out = pane_values.board(RAW)
        self.assertEqual(out, RAW)
        self.assertIsNot(out["queue_rows"][0]["wait_on"], RAW["queue_rows"][0]["wait_on"])  # a copy
        face = board_view.to_face(out, SINCE + 60)
        self.assertEqual(face["lanes"], [{"id": "A1", "title": "t" * 60, "model": "opus / high", "doing": "iş",
                                          "age": "1 dk"}])
        self.assertEqual(face["queue"][0], {"title": "Q", "state": "bekliyor", "wait": "bekliyor: A1, A2, A3"})
        self.assertEqual(face["queue"][1]["state"], "hazır")
        self.assertEqual(face["conveyorLabel"], f"durmuş · duraklatıldı · bant {'b' * 40} · hata: {'e' * 100}")
        self.assertEqual(face["readError"], "pano okunamadı")

    def test_missing_keys_stay_absent(self) -> None:
        self.assertEqual(pane_values.board({}), {})
        self.assertEqual(pane_values.board({"lanes": [{"id": "A"}], "queue_rows": [{}]}),
                         {"lanes": [{"id": "A", "doing": ""}], "queue_rows": [{}]})

    def test_flags_must_be_bool(self) -> None:
        for key in ("stale", "paused", "alive", "unreadable"):
            each(self, ("true", 1, 0, None, 1.0, [True]), lambda value: self.assertNotIn(key, self.board(**{key: value})))
        self.assertIs(self.board(unreadable=False)["unreadable"], False)

    def test_band_and_error_text_bounds(self) -> None:
        for key, size in (("band", 40), ("error", 100)):
            each(self, ("", "x" * (size + 1), 5, None, b"x", ["x"]),
                 lambda value: self.assertNotIn(key, self.board(**{key: value})))

    def test_lane_title_model_effort_bounds(self) -> None:
        for key in ("title", "model", "effort"):
            each(self, ("", "x" * 401, 1, None, ["x"]),
                 lambda value: self.assertEqual(self.lane(**{key: value}), {"id": "A1", "doing": ""}))

    def test_lane_doing_and_since_bounds(self) -> None:
        each(self, ("x" * 201, 5, None, b"x"), lambda value: self.assertEqual(self.lane(doing=value)["doing"], ""))
        each(self, (-1, 4_102_444_801, float("nan"), float("inf"), True, "1", None),
             lambda value: self.assertNotIn("since", self.lane(since=value)))
        self.assertEqual(self.lane(since=0)["since"], 0)

    def test_queue_state_must_be_ready_or_waiting(self) -> None:
        each(self, ("odd", "READY", "", 1, None, True, type("S", (str,), {})("ready")),
             lambda value: self.assertEqual(self.row(state=value), {"title": "Q"}))

    def test_bad_wait_on_drops_the_whole_key(self) -> None:
        each(self, (["A", "B", "C", "D"], [None], ["A", ""], ["A", "x" * 401], ("A",), "A", None, [1]),
             lambda value: self.assertEqual(self.row(wait_on=value, why="w"), {"title": "Q", "why": "w"}))
        self.assertEqual(self.row(wait_on=[])["wait_on"], [])
        self.assertEqual(self.row(wait_on=["x" * 400])["wait_on"], ["x" * 400])

    def test_row_title_and_why_bounds(self) -> None:
        each(self, ("", "x" * 401, 1, None), lambda value: self.assertEqual(
            pane_values.board({"queue_rows": [{"title": value, "why": value}]})["queue_rows"], [{}]))

    def test_non_mapping_rows_skipped_order_kept_and_capped(self) -> None:
        rows = [None, 1, "x", [1], ("title", "a")] + [{"title": f"r{i}"} for i in range(20)]
        self.assertEqual(self.board(queue_rows=rows)["queue_rows"], [{"title": f"r{i}"} for i in range(8)])
        lanes = [{"id": f"L{i}"} for i in range(20)]
        self.assertEqual([lane["id"] for lane in self.board(lanes=lanes)["lanes"]], [f"L{i}" for i in range(16)])

    def test_boardids1_queue_row_keeps_a_valid_slice_id_only(self) -> None:
        for good in ("S", "A1", "BOARDIDS1R", "a-b_c", "x" * 64):
            self.assertEqual(self.row(id=good), {"title": "Q", "id": good})
        each(self, ("../x", "x" * 65, "", "-a", "_a", "a.b", "a b", "a/b", 1, True, None, ["A1"],
                    type("S", (str,), {})("A1")) + HOSTILE_TEXT + HOSTILE_PATH_PARTS,
             lambda value: self.assertEqual(self.row(id=value), {"title": "Q"}) if not (
                 type(value) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value)) else None)

    def receipts(self, items):
        return self.board(control_receipts=items).get("control_receipts")

    def test_boardids1_valid_receipts_are_kept_with_exactly_five_keys(self) -> None:
        refused = dict(RECEIPT, result="refused", reason="r" * 80, at="2028-02-29T23:59:59.123456+00:00")
        self.assertEqual(self.receipts([RECEIPT, refused]), [RECEIPT, refused])
        self.assertEqual(self.receipts([dict(RECEIPT, extra=1, attn=None)]), [RECEIPT])  # extra keys ignored
        self.assertEqual(self.receipts([]), [])
        out = self.board(control_receipts=[RECEIPT])
        self.assertTrue(pane_values.is_canonical_board(out))
        self.assertFalse(pane_values.is_canonical_board(dict(out, control_receipts=[dict(RECEIPT, x=1)])))

    def test_boardids1_bad_receipt_is_dropped_and_the_rest_kept(self) -> None:
        bad = {"id": ("a" * 31, "A" * 32, "g" * 32, "a" * 33, 1, None), "action": ("odd", "PAUSE", "", 1, None),
               "result": ("ok", "Applied", "", None, True), "reason": ("r" * 81, 1, True, "a\nb", b"r"),
               "at": ("x", "2026-13-01T00:00:00Z", "2027-02-29T00:00:00Z", "2026-12-06 00:00:00Z",
                      "2026-12-06T00:00:00+03:00", 1795728601, 1795728601.0, True, None)}
        for key, values in bad.items():
            each(self, values, lambda value: self.assertEqual(
                self.receipts([dict(RECEIPT, **{key: value}), RECEIPT]), [RECEIPT]))
        each(self, (None, 1, "x", [RECEIPT], {k: v for k, v in RECEIPT.items() if k != "at"}),
             lambda value: self.assertEqual(self.receipts([value, RECEIPT]), [RECEIPT]))

    def test_boardids1_receipts_keep_the_last_twenty(self) -> None:
        items = [dict(RECEIPT, id=f"{i:032x}") for i in range(25)]
        self.assertEqual(self.receipts(items), items[5:])

    def test_boardids1_non_list_receipts_leave_the_key_absent(self) -> None:
        each(self, (None, {"a": RECEIPT}, "x", (RECEIPT,), 1, True) + HOSTILE_NUMBERS,
             lambda value: self.assertNotIn("control_receipts", self.board(control_receipts=value)))
        self.assertEqual(pane_values.receipts((RECEIPT,)), [])

    def test_boardids1_at_rule_is_the_receipt_reader_rule(self) -> None:
        from jarvis.face import conv_receipts
        self.assertEqual(pane_values._AT.pattern, conv_receipts._AT.pattern)
        self.assertEqual(pane_values._DAYS, conv_receipts._DAYS)
        self.assertEqual((pane_values._MAX_REASON, pane_values._MAX_RECEIPTS), (conv_receipts.MAX_REASON,
                                                                                conv_receipts.MAX_ITEMS))
        self.assertEqual(pane_values._ACTIONS, conv_receipts.ACTIONS)
        self.assertEqual(pane_values._RECEIPT_ID.pattern, conv_receipts._ID.pattern)
        for at in ("2026-12-06T00:00:00Z", "2028-02-29T00:00:00Z", "2100-02-29T00:00:00Z", "2026-04-31T00:00:00Z",
                   "2026-12-06T24:00:00Z", "2026-12-06T00:00:00.1+00:00", "x", 1, True, None):
            self.assertIs(pane_values._at(at), conv_receipts._at(at), at)


class StaticTests(unittest.TestCase):
    def test_k41_no_attention_or_out_now_source_in_the_board_path(self) -> None:
        from jarvis.face import pane_values
        for module in (board, board_src, board_view, pane_values):
            tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
            texts = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and type(n.value) is str]
            with self.subTest(module=module.__name__):
                self.assertEqual([t for t in texts if "attention" in t or "out_now" in t], [])

    def test_n3_no_write_mode_no_network_or_process_import(self) -> None:
        text = SOURCE.read_text(encoding="utf-8")
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                for name in names:
                    self.assertNotRegex(name, r"^(socket|subprocess|os|shutil|urllib|http|ssl|sqlite3|asyncio|"
                                              r"threading|multiprocessing|pathlib|json|tempfile|io|msvcrt|jarvis\.face\.port)")
            if isinstance(node, ast.Call) and isinstance(node.func, (ast.Name, ast.Attribute)):
                called = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
                self.assertNotIn(called, {"open", "write", "write_text", "write_bytes", "mkdir", "touch", "unlink",
                                          "rename", "replace", "locking", "remove", "exec", "eval"})
        self.assertNotRegex(text, r"['\"][rwax]?[wax+]b?['\"]")
        self.assertNotIn("environ", text)
        self.assertNotIn("getenv", text)


if __name__ == "__main__":
    unittest.main()
