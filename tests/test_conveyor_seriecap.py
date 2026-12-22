"""SERIECAP1: the series cap and a declared last round park the series visibly."""

import json
import os
import unittest
from unittest import mock

import tests.test_conveyor as tc
from tests import adversarial

conveyor = tc.conveyor


class TestSeriesPark(tc.TestReviewAutoFix):
    """A capped or last-round review parks its series: one record, one event, one page; no FIX."""

    def park(self):
        return self.base / conveyor.SERIES_PARK

    def recs(self):
        f = self.park()
        return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines() if x] if f.exists() else []

    def pages(self):  # PAGESPLIT1: a series park is an orchestrator page (orch_inbox.jsonl), never the phone
        f, p = self.base / "orch_inbox.jsonl", self.c.pager_file
        self.assertEqual(json.loads(p.read_text(encoding="utf-8")).get("pending", []) if p.exists() else [], [])
        return [json.loads(x)["text"] for x in f.read_text(encoding="utf-8").split("\n") if x] if f.exists() else []

    def add(self, *extra):
        """Extra backlog slices, built from the SRC one (so each is a valid slice)."""
        f = self.base / "backlog.json"
        b = json.loads(f.read_text(encoding="utf-8"))
        sl = b["slices"] if isinstance(b, dict) else b
        src = {k: v for k, v in next(s for s in sl if s["id"] == "SRC").items()
               if k not in ("series", "last_round", "auto_fix")}  # only what each extra slice says
        for kw in extra:
            sl.append({**src, "files": ["scripts/z.py"], "prompt": f"build/conveyor/prompts/{kw['id']}.md", **kw})
        f.write_text(json.dumps(b), encoding="utf-8")

    def no_fix(self):
        self.assertEqual((self.ev("autofix_queued"), self.entry()), ([], []))
        self.assertFalse(self.prompt("SRCFIX").exists())
        self.assertFalse((self.base / "ack" / conveyor.ack_name("CLREV-SRC")).exists())

    def parked_once(self, reason):
        [r] = self.recs()
        self.assertEqual(r, {"series": "SRC", "src": "CLREV-SRC", "sha": self.SHA, "reason": reason,
                             "findings": ["F1"], "at": self.t})
        self.assertEqual([(e["series"], e["src"], e["reason"]) for e in self.ev("series_park")],
                         [("SRC", "CLREV-SRC", reason)])
        self.assertEqual(self.pages().count("series parked: SRC"), 1)
        self.assertEqual(self.ev("series_park_write_failed"), [])
        self.no_fix()

    # ---- acceptance 1 / negative 1 ----------------------------------------------------
    def test_third_review_with_two_auto_fix_slices_parks(self):
        self.ready()
        ap = self.state()
        ap.setdefault("autofix", {}).update({  # two auto FIX slices already queued in series SRC
            "CLREV-SRC@" + "a" * 16: {"series": "SRC", "id": "SRCFIX1", "at": self.t},
            "CDX-SRC@" + "b" * 16: {"series": "SRC", "id": "SRCFIX2", "at": self.t}})
        self.blocked(self.FIX, ap)
        self.parked_once("series_cap")
        self.assertIn("series cap", self.ev("autofix_skipped")[-1]["reason"])  # the skip event stays
        self.assertNotIn("gate", self.park().read_text(encoding="utf-8"))  # ids only, no finding text

    def test_auto_fix_counter_cap_parks(self):
        self.ready()
        self.patch_src(auto_fix=2)
        self.blocked(self.FIX)
        self.parked_once("series_cap")

    # ---- acceptance 1 / negative 2 ----------------------------------------------------
    def test_same_series_sha_parks_once_across_rounds(self):
        self.ready()
        self.patch_src(auto_fix=2)
        self.blocked(self.FIX)
        self.blocked(self.FIX)  # a fresh state read: the review key is not remembered
        ap = self.state()
        for r in ap["chain"].values():
            r["steps"].append("CDX-SRC")
        self.blocked("F2 BLOCKER other\n" + self.FIX, ap, name="CDX-SRC")  # other review, same sha
        self.assertEqual(len(self.recs()), 1)
        self.assertEqual(len(self.ev("series_park")), 1)
        self.assertEqual(self.pages().count("series parked: SRC"), 1)

    def test_park_is_never_removed(self):
        self.ready()
        self.patch_src(auto_fix=2)
        self.blocked(self.FIX)
        before = self.park().read_bytes()
        self.patch_src(auto_fix=0)  # nothing in the backlog unparks it
        self.blocked("F3 MAJOR again\n" + self.FIX)
        self.assertTrue(self.park().read_bytes().startswith(before))
        self.assertEqual(len(self.recs()), 1)

    # ---- acceptance 2 / negative 3 ----------------------------------------------------
    def test_last_round_on_the_reviewed_slice_gives_no_fix_at_n1(self):
        self.ready()
        self.patch_src(last_round=True)
        self.blocked(self.FIX)
        self.parked_once("last_round")
        self.assertIn("last round: SRC", self.ev("autofix_skipped")[-1]["reason"])

    def test_last_round_on_the_reviewed_slice_of_another_root(self):
        self.ready()
        self.patch_src(series="ROOT", last_round=True)  # no ROOT slice: only SRC itself says so
        self.blocked(self.FIX)
        self.assertEqual([(r["series"], r["reason"]) for r in self.recs()], [("ROOT", "last_round")])
        self.no_fix()

    def test_non_object_pager_file_does_not_raise(self):
        self.ready()
        self.patch_src(auto_fix=2)
        self.c.pager_file.parent.mkdir(parents=True, exist_ok=True)
        self.c.pager_file.write_text("[1]", encoding="utf-8")
        self.blocked(self.FIX)
        self.assertEqual(len(self.ev("series_park")), 1)
        self.assertEqual(len(self.recs()), 1)

    def test_last_round_on_the_series_root(self):
        self.ready()
        self.patch_src(series="ROOT")
        self.add({"id": "ROOT", "last_round": True})
        self.blocked(self.FIX)
        [r] = self.recs()
        self.assertEqual((r["series"], r["reason"]), ("ROOT", "last_round"))
        self.no_fix()

    def test_last_round_on_a_series_member(self):
        self.ready()
        self.add({"id": "SRCFIX9", "series": "SRC", "last_round": True})
        self.blocked(self.FIX)
        self.parked_once("last_round")

    def test_last_round_elsewhere_does_not_park(self):
        self.ready()
        self.add({"id": "OTHER9", "series": "OTHER", "last_round": True})
        self.blocked(self.FIX)
        self.assertFalse(self.park().exists())
        self.assertEqual(len(self.entry()), 1)

    # ---- acceptance 2 / negative 4 ----------------------------------------------------
    def test_validate_slice_last_round_is_true_or_absent(self):
        self.start()
        b = json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))
        s = next(x for x in (b["slices"] if isinstance(b, dict) else b) if x["id"] == "SRC")
        s.pop("last_round", None)
        self.assertIsNone(conveyor.validate_slice(s))
        self.assertIsNone(conveyor.validate_slice({**s, "last_round": True}))

        def bad(v):
            self.assertEqual(conveyor.validate_slice({**s, "last_round": v}), "bad last_round")
        adversarial.each(self, ("yes", 1, False, 0, None, "true", [True], {"x": True},
                                *adversarial.HOSTILE_NUMBERS[1:]), bad)
        adversarial.each(self, adversarial.HOSTILE_TEXT[:5], bad)

    def test_bad_last_round_slice_is_not_loaded(self):
        self.ready()
        self.patch_src(last_round="yes")
        self.blocked(self.FIX)
        self.assertIn("no chain source", self.ev("autofix_skipped")[-1]["reason"])
        self.assertFalse(self.park().exists())

    # ---- negative 5 ----------------------------------------------------------------
    def test_minor_only_review_does_not_park(self):
        self.ready()
        self.patch_src(auto_fix=2, last_round=True)
        self.blocked("F1 MINOR x\nF2 NIT y\nFIX SLICE: SRCFIX - y\n")
        self.assertFalse(self.park().exists())
        self.assertEqual((self.ev("series_park"), self.pages()), ([], []))

    # ---- acceptance 5 / negative 6 -------------------------------------------------
    def test_unwritable_park_file_does_not_raise_and_still_emits(self):
        self.ready()
        self.patch_src(auto_fix=2)
        self.park().mkdir()  # a directory where the file goes: open() fails
        self.blocked(self.FIX)
        self.assertEqual(len(self.ev("series_park_write_failed")), 1)
        self.assertEqual(len(self.ev("series_park")), 1)
        self.assertIn("series parked: SRC", self.pages())
        self.no_fix()

    def test_failing_event_and_page_do_not_raise(self):
        self.ready()
        self.c.event = mock.Mock(side_effect=OSError("disk"))
        self.c.page = mock.Mock(side_effect=OSError("disk"))
        self.c.series_park("SRC", "CLREV-SRC", self.SHA, "series_cap", "F1 MAJOR x\n")
        self.assertEqual(len(self.recs()), 1)
        self.c.page.assert_called_once_with("series parked: SRC", to="orch")

    # ---- input contract ------------------------------------------------------------
    def test_findings_are_capped_f_line_ids_only(self):
        self.ready()
        text = ("F1 MAJOR a\n> F2 BLOCKER b\nF1 MAJOR dup\nF3 MINOR c\nF4 NIT d\nF1234 MAJOR e\n"
                "F١ MAJOR arabic digit\nxF5 MAJOR not at line start\n- F6 BLOCKER f\n")
        self.c.series_park("SRC", "CLREV-SRC", self.SHA, "series_cap", text)
        self.assertEqual(self.recs()[0]["findings"], ["F1", "F2", "F6"])

    def test_tail_over_one_mib_still_dedupes(self):
        self.ready()
        rec = {"series": "SRC", "sha": self.SHA, "reason": "series_cap"}
        with open(self.park(), "wb") as f:
            f.truncate(2 << 20)  # sparse: no real large write
        with open(self.park(), "ab") as f:
            f.write(b"\n" + json.dumps(rec).encode("utf-8") + b"\n")
        self.c.series_park("SRC", "CLREV-SRC", self.SHA, "series_cap", "F1 MAJOR x\n")
        self.assertEqual(self.ev("series_park"), [])
        self.assertEqual(os.path.getsize(self.park()), (2 << 20) + len(json.dumps(rec)) + 2)

    def test_tail_cut_line_is_not_a_record(self):
        self.ready()
        rec = json.dumps({"series": "SRC", "sha": self.SHA}).encode("utf-8")
        self.park().write_bytes(b"x" * 40 + rec + b"\n")  # whole line is not JSON; its tail is
        with mock.patch.object(conveyor, "SERIES_PARK_TAIL", len(rec)):  # the window starts at "{"
            self.c.series_park("SRC", "CLREV-SRC", self.SHA, "series_cap", "F1 MAJOR x\n")
        self.assertEqual(len(self.ev("series_park")), 1)

    def test_oversize_bad_utf8_and_non_object_lines_are_skipped(self):
        self.ready()
        big = json.dumps({"series": "SRC", "sha": self.SHA, "pad": "p" * conveyor.SERIES_PARK_LINE})
        self.park().write_bytes(big.encode("utf-8") + b"\n\xff\xfe{\n[1]\n\"s\"\n{\"series\": \n")
        self.c.series_park("SRC", "CLREV-SRC", self.SHA, "series_cap", "F1 MAJOR x\n")
        self.assertEqual(len(self.ev("series_park")), 1)
        self.assertEqual(self.c.series_park_read()[0][-1]["reason"], "series_cap")

    def test_park_after_a_partial_line_from_another_writer_still_dedupes(self):
        self.ready()
        self.park().write_bytes(b'{"series": "OTHER", "sh')  # another writer stopped mid-line
        self.c.series_park("SRC", "CLREV-SRC", self.SHA, "series_cap", "F1 MAJOR x\n")
        self.c.series_park("SRC", "CLREV-SRC", self.SHA, "series_cap", "F1 MAJOR x\n")
        [r] = self.c.series_park_read()[0]
        self.assertEqual((r["series"], r["sha"]), ("SRC", self.SHA))
        self.assertEqual(len(self.ev("series_park")), 1)


for _n in dir(tc.TestReviewAutoFix):  # run only this file's tests, not the inherited ones
    if _n.startswith("test_") and _n not in TestSeriesPark.__dict__:
        setattr(TestSeriesPark, _n, None)


if __name__ == "__main__":
    unittest.main()
