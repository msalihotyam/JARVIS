"""N6DRILLTABLE1 (K260-2): dev/n6/DRILL_TABLE.md and scripts/n6_drill_table.ROWS say the same thing, the
last row is the NOT_YET catch-all, every K260-2 bullet has its row, and overall() ranks NOT_YET > FAIL > PASS."""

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
RULE = ("1) any row NOT_YET -> NOT_YET","2) else lost > 0 or doubled > 0 -> FAIL", "3) else PASS")


def doc_rows(text: str) -> list[dict]:
    rows = []
    for line in text.splitlines():
        if line.startswith("| DT"):
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            rows.append(dict(zip(table.FIELDS, cells, strict=True)))
    return rows


def disagreements(text: str, rows) -> list[str]:
    got, want = doc_rows(text), [dict(r) for r in rows]
    out = [f"{len(got)} doc rows, {len(want)} ROWS"] if len(got) != len(want) else []
    out += [f"row {i}: doc {g} != ROWS {w}" for i, (g, w) in enumerate(zip(got, want)) if g != w]
    if any(r["outcome"] not in table.OUTCOMES for r in got + want):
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

    def test_neg_overall_not_yet_beats_lost_and_doubled(self):
        for outcomes in (["lost", "NOT_YET"], ["doubled", "NOT_YET"], ["NOT_YET", "lost", "doubled", "ok"],
                         ["NOT_YET"], []):
            with self.subTest(outcomes=outcomes):
                self.assertEqual(table.overall(outcomes), "NOT_YET")
        self.assertEqual(table.overall(iter(["ok", "lost", "NOT_YET"])), "NOT_YET")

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


if __name__ == "__main__":
    unittest.main()
