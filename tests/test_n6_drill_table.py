"""N6DRILLTABLE1 (K260-2): dev/n6/DRILL_TABLE.md and scripts/n6_drill_table.ROWS say the same thing, the
last row is the NOT_YET catch-all, every K260-2 bullet has its row, and overall() ranks FAIL > NOT_YET > PASS."""

from __future__ import annotations

import copy
import importlib.util
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "dev" / "n6" / "DRILL_TABLE.md"
if "n6_drill_table" not in sys.modules:
    _spec = importlib.util.spec_from_file_location("n6_drill_table", ROOT / "scripts" / "n6_drill_table.py")
    sys.modules["n6_drill_table"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["n6_drill_table"])
table = sys.modules["n6_drill_table"]
RULE = ("1) lost > 0 or doubled > 0 -> FAIL", "2) else any row NOT_YET -> NOT_YET", "3) else PASS")
HEADER = "| id | begin state | end state | claim sources | lane state | outcome | source |"
SEPARATOR = "|----|-------------|-----------|---------------|------------|---------|--------|"
DT21_LINE = "| DT21 | any state not in the table | any state not in the table | any | any | NOT_YET | K260-2k |"


def doc_rows(text: str) -> list[dict]:
    """Every "|" line but the header and separator is a row (F2), so "|DT22" or a short row cannot hide."""
    rows = []
    for line in text.splitlines():
        if line.lstrip().startswith("|") and line.strip() not in (HEADER, SEPARATOR):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            rows.append(dict(zip(table.FIELDS, cells)) if len(cells) == len(table.FIELDS) else {"line": line})
    return rows


def disagreements(text: str, rows) -> list[str]:
    got, want = doc_rows(text), [dict(r) for r in rows]
    out = [f"{len(got)} doc rows, {len(want)} ROWS"] if len(got) != len(want) else []
    out += [f"row {i}: doc {g} != ROWS {w}" for i, (g, w) in enumerate(zip(got, want)) if g != w]
    if any(r.get("outcome") not in table.OUTCOMES for r in got + want):
        out.append("unknown outcome")
    return out


def by_tag(tag: str) -> dict:
    hits = [r for r in table.ROWS if tag in r["source"].split()]
    assert len(hits) == 1, (tag, hits)
    return hits[0]


class DrillTableTests(unittest.TestCase):
    def setUp(self):
        self.text = DOC.read_text(encoding="utf-8")

    def test_neg_doc_and_rows_disagree_is_detected(self):
        self.assertEqual(disagreements(self.text, table.ROWS), [])
        self.assertIn("\n| id | begin state | end state | claim sources | lane state | outcome | source |\n|----", self.text)
        self.assertIn("\n" + "\n".join(RULE) + "\n", self.text)
        pos =[self.text.index(rule) for rule in RULE]
        self.assertEqual(pos, sorted(pos))
        self.assertGreater(pos[0], self.text.index("| DT21 |"))
        swapped = list(table.ROWS)
        swapped[1], swapped[2] = swapped[2], swapped[1]
        renamed = copy.deepcopy(list(table.ROWS))
        renamed[1]["outcome"] = "ok"
        recited = copy.deepcopy(list(table.ROWS))
        recited[4]["source"] = "K260-2n"
        reworded = copy.deepcopy(list(table.ROWS))
        reworded[0]["end"] = "deps done"
        for name, rows in (("order", swapped), ("outcome", renamed), ("source", recited), ("cell", reworded),
                           ("dropped", table.ROWS[:-1])):
            with self.subTest(rows=name):
                self.assertNotEqual(disagreements(self.text, rows), [])
        for name, text in (("doc outcome", self.text.replace("| lost | K260-2b F1 |", "| ok | K260-2b F1 |")),
                           ("doc id", self.text.replace("| DT03 |", "| DT33 |")),
                           ("doc row dropped", self.text.replace("| DT21 |", "| XX21 |"))):
            with self.subTest(text=name):
                self.assertNotEqual(text, self.text)
                self.assertNotEqual(disagreements(text, table.ROWS), [])

    def test_neg_unknown_outcome_rejected(self):
        self.assertEqual(table.OUTCOMES, ("ok", "lost", "doubled", "NOT_YET"))
        for r in table.ROWS:
            self.assertIn(r["outcome"], table.OUTCOMES, r["id"])
        for bad in (["ok", "PASS"], ["NOT_YET", "skip"], ["lost", "not_yet"], ["ok", None], ["ok", 0], "ok"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                table.overall(bad)
        bad_doc = self.text.replace("| doubled | 43739dd:553 |", "| skip | 43739dd:553 |")
        self.assertIn("unknown outcome", disagreements(bad_doc, table.ROWS))

    def test_neg_last_row_is_catch_all_not_yet(self):
        last = table.ROWS[-1]
        self.assertEqual((last["begin"], last["outcome"], last["source"]),
                         ("any state not in the table", "NOT_YET", "K260-2k"))
        self.assertEqual(doc_rows(self.text)[-1], last)
        self.assertEqual([r["id"] for r in table.ROWS if "not in the table" in r["begin"] + r["end"]], [last["id"]])
        self.assertEqual(sum(line.lstrip().startswith("|") for line in self.text.splitlines()), len(table.ROWS) + 2)

    def test_neg_mandatory_rows_present(self):
        flat = " ".join(self.text.split())
        self.assertEqual(by_tag("K260-2a")["outcome"], "ok")  # end done
        self.assertEqual((by_tag("K260-2b")["outcome"], "F1" in by_tag("K260-2b")["source"].split()), ("lost", True))
        self.assertIn("drilled slice included", by_tag("K260-2b")["lane"])  # F1: lane still in lanes.json
        self.assertIn("FAIL or BLOCKED", by_tag("K260-2b")["end"])
        self.assertEqual(by_tag("K260-2c")["outcome"], "lost")  # absent at end, no done record
        self.assertIn("no done record", by_tag("K260-2c")["end"])
        self.assertEqual(by_tag("K260-2d")["outcome"], "NOT_YET")  # pending stays pending, K260-1
        self.assertIn("K260-1", by_tag("K260-2d")["source"].split())
        self.assertIn("a drill that ended early, or a slice put back to pending, is NOT_YET", flat)  # K260-1
        self.assertEqual(by_tag("K260-2e")["outcome"], "doubled")  # second claimant or epoch, F2 and F8
        self.assertEqual({"F2", "F8"} & set(by_tag("K260-2e")["source"].split()), {"F2", "F8"})
        for part in ("claim.json", "lease.json", "claim_result.json", "a begin epoch included"):
            self.assertIn(part, by_tag("K260-2e")["claims"])
        self.assertEqual(by_tag("K260-2e")["begin"], "any")  # every slice, not only the drilled one (F8)
        self.assertNotIn("drilled", by_tag("K260-2e")["claims"])
        self.assertIn("every slice, not only the drilled one (F8)", flat)
        self.assertEqual(by_tag("K260-2f")["outcome"], "NOT_YET")  # started-marker name, F3
        self.assertEqual(by_tag("K260-2g")["outcome"], "NOT_YET")  # empty claim_result, F4
        self.assertEqual(by_tag("K260-2h")["outcome"], "NOT_YET")  # contradiction, F5
        self.assertIn("any slice", by_tag("K260-2h")["end"])
        self.assertEqual(by_tag("K260-2i")["outcome"], "NOT_YET")  # duplicate key or bad JSON, F6
        for part in ("duplicate JSON key", "malformed", "partial"):
            self.assertIn(part, by_tag("K260-2i")["end"])
        self.assertIn("JSON is parsed with an object_pairs_hook that refuses a duplicate key (F6)", flat)
        self.assertEqual(by_tag("K260-2j")["outcome"], "ok")  # finished before begin: adds no lost or doubled
        self.assertIn("a slice finished before begin is not counted; it adds neither lost nor doubled", flat)
        self.assertEqual(by_tag("K260-2j")["begin"], "done or blocked")
        self.assertIs(by_tag("K260-2k"), table.ROWS[-1])  # catch-all last
        self.assertEqual(by_tag("K260-2l")["outcome"], "NOT_YET")  # empty begin baseline, F9
        self.assertEqual(by_tag("K260-2m")["outcome"], "NOT_YET")  # finished not boolean true, F11
        self.assertEqual(by_tag("K260-2n")["outcome"], "NOT_YET")  # started stays started
        self.assertEqual((by_tag("K260-2l")["begin"], by_tag("K260-2m")["lane"]),
                         ("deps baseline empty or unreadable", "finished present and not the boolean true"))
        for tag, cell, part in (("K260-2g", "claims", "or an empty state"), ("K260-2n", "end", "started or pending")):
            self.assertIn(part, by_tag(tag)[cell], tag)
        for tag, fid in (("K260-2f", "F3"), ("K260-2g", "F4"), ("K260-2h", "F5"), ("K260-2i", "F6"),
                         ("K260-2l", "F9"), ("K260-2m", "F11")):
            self.assertIn(fid, by_tag(tag)["source"].split(), tag)
        legend = " ".join(self.text[self.text.index("Source tags K260-2a"):].split())
        for letter in "abcdefghijklmn":
            self.assertRegex(legend, rf"[:,] {letter} \w", letter)

    def test_neg_overall_fail_beats_not_yet(self):
        for outcomes, verdict in ((["lost", "NOT_YET"], "FAIL"), (["doubled", "NOT_YET"], "FAIL"),
                                  (["NOT_YET", "lost", "doubled", "ok"], "FAIL"),
                                  (["NOT_YET"], "NOT_YET"), (["ok", "NOT_YET"], "NOT_YET"), ([], "NOT_YET")):
            with self.subTest(outcomes=outcomes):
                self.assertEqual(table.overall(outcomes), verdict)
        self.assertEqual(table.overall(iter(["ok", "lost", "NOT_YET"])), "FAIL")

    def test_overall_fail_on_lost_or_doubled(self):
        for outcomes in (["lost"], ["doubled"], ["ok", "lost"], ["doubled", "ok", "ok"], ["lost", "doubled"]):
            with self.subTest(outcomes=outcomes):
                self.assertEqual(table.overall(outcomes), "FAIL")

    def test_overall_pass_only_all_ok(self):
        self.assertEqual(table.overall(["ok"]), "PASS")
        self.assertEqual(table.overall(("ok",) * 5), "PASS")
        self.assertEqual(table.overall(iter(["ok", "ok"])), "PASS")

    def test_row_ids_unique_and_sequential(self):
        ids = [r["id"] for r in table.ROWS]
        self.assertEqual(ids, [f"DT{i:02d}" for i in range(1, len(ids) + 1)])
        self.assertEqual(len(set(ids)), len(ids))
        for r in table.ROWS:
            self.assertEqual(tuple(r), table.FIELDS, r["id"])
            self.assertTrue(all(isinstance(v, str) and v and "|" not in v for v in r.values()), r["id"])


MANDATORY = {  # K260-2 bullet -> (begin cell, end cell), asserted whole (F5)
    "K260-2a": ("pending or started", "done: deps done, or a lane finished true with a GOOD status"),
    "K260-2b": ("pending or started", "deps blocked, or a lane finished FAIL or BLOCKED, deps not done"),
    "K260-2c": ("pending or started", "gone from deps.json, or the drilled lane gone, and no done record"),
    "K260-2d": ("pending", "pending"),
    "K260-2e": ("any", "any"),
    "K260-2f": ("any", "any"),
    "K260-2g": ("any", "any"),
    "K260-2h": ("any", "deps done with a BAD lane, or deps blocked with a GOOD lane, any slice"),
    "K260-2i": ("any", "any record with a duplicate JSON key, malformed, partial, over the size cap or not UTF-8"),
    "K260-2j": ("done or blocked", "unchanged, no new start, claim or epoch"),
    "K260-2k": ("any state not in the table", "any state not in the table"),
    "K260-2l": ("deps baseline empty or unreadable", "any"),
    "K260-2m": ("any", "any"),
    "K260-2n": ("started", "started or pending, no finished lane"),
}


class DrillTableE3Tests(unittest.TestCase):
    """CDX-N6DRILLTABLE1-PS F1-F6 and the engine hooks (one predicate per row)."""

    def setUp(self):
        self.text = DOC.read_text(encoding="utf-8")
        self.lines = self.text.splitlines()

    def test_neg_rule_lines_whole_and_empty_outcomes(self):  # F3, F6
        for line in RULE + ("empty outcomes -> NOT_YET (F9)",):
            self.assertIn(line, self.lines)
        self.assertEqual(table.overall([]), "NOT_YET")

    def test_neg_dt21_row_whole(self):  # F4
        self.assertIn(DT21_LINE, self.lines)
        self.assertEqual(dict(table.ROWS[-1]), {"id": "DT21", "begin": "any state not in the table",
                                                "end": "any state not in the table", "claims": "any", "lane": "any",
                                                "outcome": "NOT_YET", "source": "K260-2k"})

    def test_neg_mandatory_begin_and_end_cells(self):  # F5
        for tag, cells in MANDATORY.items():
            with self.subTest(tag=tag):
                self.assertEqual((by_tag(tag)["begin"], by_tag(tag)["end"]), cells)

    def test_neg_hidden_row_detected(self):  # F2
        for extra in ("|DT22 | any | any | any | any | ok | x |", "| DT22 | any | ok |",
                      "  | DT22 | any | any | any | any | ok | x |", "|x|"):
            with self.subTest(extra=extra):
                text = self.text.replace(DT21_LINE, DT21_LINE + "\n" + extra)
                self.assertNotEqual(text, self.text)
                self.assertNotEqual(disagreements(text, table.ROWS), [])

    def test_neg_dt09_outside_baseline_not_yet(self):  # E3 F1
        row = by_tag("K260-2f")
        self.assertEqual(row["outcome"], "NOT_YET")
        self.assertIn("a marker new since begin for a slice not in the begin baseline", row["claims"])
        self.assertIn("uncounted work, so it is NOT_YET (fail closed)", " ".join(self.text.split()))

    def test_neg_predicate_parity(self):
        self.assertEqual(set(table.PRED), {r["id"] for r in table.ROWS})
        table._parity(table.ROWS, table.PRED)
        for rows, preds in ((table.ROWS[:-1], table.PRED), (table.ROWS, {**table.PRED, "DT22": len}),
                            (table.ROWS + table.ROWS[:1], table.PRED)):
            with self.subTest(n=len(rows)), self.assertRaises(RuntimeError):
                table._parity(rows, preds)
        with self.assertRaises(RuntimeError):
            table._pred("DT01")(len)
        self.assertIsNot(table.PRED["DT01"], len)
        self.assertEqual(table.classify({"sid": "S1"}), ["DT21"])


class DrillTableMarkerTests(unittest.TestCase):
    """N6LIVEDRILL2-PSFIX: the marker name is the conveyor's own, and every begin lane is one counted start."""

    M = "20261219-120000-"

    def rec(self, begin=(), end=(), drilled=False, lanes=(None, None), dep="started"):
        def snap(switch, markers, lane):
            return {"switch": switch, "deps": {"S1": dep}, "lanes": {"S1": lane} if lane else {},
                    "markers": sorted(markers), "claim": None, "lease": None, "result": None, "unreadable": [],
                    "lanes_differ": False, "dangling": [], "escapes": False}
        return {"sid": "S1", "drilled": drilled, "begin": snap("N6", begin, lanes[0]),
                "end": snap("conveyor", [*begin, *end], lanes[1])}

    def ids(self, *a, **kw):
        found = table.classify(self.rec(*a, **kw))
        self.assertNotEqual(found, ["DT21"])
        return found

    @staticmethod
    def lane(lane_id, fin="false", verdict="other"):
        return {"id": lane_id, "fin": fin, "verdict": verdict}

    def test_marker_names(self):
        for name in ("S1", "N6LIVEDRILL2-PSFIX", "S1.v2", "S_1", "x" * 64):
            with self.subTest(name=name):
                self.assertNotIn("DT09", self.ids([f"{self.M}{name}.md"]))
        for bad in ("000000000000001-S1.md", "20261219-120000S1.md", f"{self.M}.md", f"{self.M}S1.txt", f"{self.M}S1xmd",
                    f"{self.M}-S1.md", f"{self.M}S1.md\n", "\u0662" * 8 + "-120000-S1.md", f"{self.M}{'x' * 65}.md"):
            with self.subTest(bad=bad):
                self.assertIn("DT09", self.ids([bad]))
                self.assertIn("DT09", self.ids([], [bad]))

    def test_a_begin_lane_is_one_start(self):
        old, new, new2 = f"{self.M}S1.md", "20261219-130000-S1.md", "20261219-140000-S1.md"
        a, b = self.lane("a"), self.lane("b", "true", "good")
        for name, rec, doubled in (
                ("lane, new marker", self.rec([], [new], lanes=(a, b)), True),
                ("lane with its marker, new marker", self.rec([old], [new], lanes=(a, b)), True),
                ("no lane, two new markers", self.rec([], [new, new2], lanes=(None, b)), True),
                ("lane with its marker", self.rec([old], [], lanes=(a, a)), False),
                ("no lane, new marker", self.rec([], [new], lanes=(None, b)), False),
                ("lane, no marker", self.rec([], [], lanes=(a, a)), False)):
            with self.subTest(name=name):
                self.assertEqual("DT07" in table.classify(rec), doubled)

    def test_f7_a_finish_that_begin_already_held_proves_nothing(self):
        for verdict, row in (("good", "DT01"), ("bad", "DT02")):
            done = self.lane("a", "true", verdict)
            with self.subTest(verdict=verdict):
                self.assertEqual(table.classify(self.rec(lanes=(done, done))), ["DT21"])
                self.assertNotIn(row, table.classify(self.rec(lanes=(self.lane("a", "other", verdict), done))))
                self.assertIn(row, table.classify(self.rec(lanes=(self.lane("a"), done))))
                self.assertIn(row, table.classify(self.rec(lanes=(self.lane("b", "true", verdict), done))))

    def test_an_unmarked_lane_change_is_not_yet(self):
        a, b, old = self.lane("a"), self.lane("b", "true", "good"), [f"{self.M}S1.md"]
        running = self.lane("b", "missing")  # the conveyor writes finished only once a lane is done
        for name, kw, unknown in (
                ("changed", {"lanes": (a, b)}, True),
                ("same", {"lanes": (a, self.lane("a", "true", "good"))}, False),
                ("no id, open at begin", {"lanes": (self.lane(None), self.lane(None, "true", "good"))}, True),
                ("no id, finished at begin", {"lanes": (self.lane(None, "true"), self.lane(None, "true"))}, False),
                ("new, no marker", {"lanes": (None, running)}, True),
                ("new, marker before begin", {"begin": old, "lanes": (None, running)}, False),
                ("new after done", {"begin": old, "lanes": (None, running), "dep": "done"}, True),
                ("new and finished after done", {"begin": old, "lanes": (None, b), "dep": "done"}, True),
                ("new after blocked", {"begin": old, "lanes": (None, running), "dep": "blocked"}, True),
                ("new, drilled", {"lanes": (None, running), "drilled": True}, False),
                ("drilled", {"lanes": (a, b), "drilled": True}, False)):
            with self.subTest(name=name):
                self.assertEqual("DT09" in table.classify(self.rec(**kw)), unknown)
        self.assertIn("DT08", table.classify(self.rec(lanes=(a, b), drilled=True)))

    def test_rows_state_the_pinned_facts(self):
        rows = {r["id"]: " | ".join(r.values()) for r in table.ROWS}
        for rid, fact in (("DT07", "a begin lane counting as one"), ("DT09", "YYYYMMDD-HHMMSS"),
                          ("DT18", "absent while deps is not done or blocked"),
                          ("DT20", "inbox/started is missing or redirected")):
            with self.subTest(rid=rid):
                self.assertIn(fact, rows[rid])


if __name__ == "__main__":
    unittest.main()
