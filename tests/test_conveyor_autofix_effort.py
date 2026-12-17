"""CONVEFFORT1: the second (last) auto FIX of a series runs one effort level above its source."""

import json
import unittest

import tests.test_conveyor as tc
from tests import adversarial

conveyor = tc.conveyor
NOTE = "; effort+1 on the 2nd FIX"
CAP = "; effort capped at xhigh"


class TestAutoFixEffort(tc.TestReviewAutoFix):
    """FIX 1 keeps the source effort, FIX 2 takes the next level, never above xhigh, the cap still parks."""

    def fix(self, nid):
        return f"F1 MAJOR the gate is open\nFIX SLICE: {nid} - close the gate\n"

    def queued(self, nid):
        [e] = [e for e in self.ev("autofix_queued") if e["id"] == nid]
        [new] = self.entry(nid)
        head = self.prompt(nid).read_text(encoding="utf-8").split("\n", 1)[0]
        return e, new, head

    def test_two_reviews_on_one_series_bump_only_the_second_fix(self):
        self.ready()
        ap = self.blocked(self.fix("SRCFIX"))  # FIX 1 (n=1)
        self.blocked(self.fix("SRCFIX2"), ap)  # a second BLOCKED review of the series: FIX 2 (n=2)
        e1, new1, head1 = self.queued("SRCFIX")
        self.assertEqual((new1["effort"], new1["route"], new1["auto_fix"]),
                         ("medium", "escalated after BLOCKED", 1))
        self.assertEqual({k: e1[k] for k in ("src", "id", "model", "effort", "route", "auto_fix")},
                         {"src": "SRC", "id": "SRCFIX", "model": "opus", "effort": "medium",
                          "route": "escalated after BLOCKED", "auto_fix": 1})
        self.assertIn("model=opus effort=medium", head1)
        e2, new2, head2 = self.queued("SRCFIX2")
        self.assertEqual({k: e2[k] for k in ("src", "id", "model", "effort", "route", "auto_fix")},
                         {"src": "SRC", "id": "SRCFIX2", "model": "opus", "effort": "high",
                          "route": "escalated after BLOCKED" + NOTE, "auto_fix": 2})
        self.assertEqual((new2["model"], new2["effort"], new2["route"], new2["series"], new2["auto_fix"]),
                         ("opus", "high", "escalated after BLOCKED" + NOTE, "SRC", 2))
        self.assertIn("model=opus effort=high", head2)
        self.assertIsNone(conveyor.check_header(head2)[1])

    def test_each_level_steps_once_and_caps_at_xhigh(self):
        self.ready()
        for i, (src, want, note) in enumerate((("medium", "high", NOTE), ("high", "xhigh", NOTE),
                                               ("xhigh", "xhigh", ""), ("max", "xhigh", CAP))):
            with self.subTest(src=src):
                self.patch_src(effort=src, auto_fix=1, model="opus")  # the source is FIX 1 (n=2)
                nid = f"SRCFIX{i}"
                self.blocked(self.fix(nid))
                e, new, head = self.queued(nid)
                self.assertEqual((e["effort"], new["effort"], new["model"], new["auto_fix"]), (want, want, "opus", 2))
                self.assertEqual((e["route"], new["route"]), ("source model" + note,) * 2)
                self.assertIn(f"effort={want}", head)

    def test_first_fix_caps_a_max_source_at_xhigh(self):
        self.ready()
        self.patch_src(effort="max", model="opus")
        self.blocked(self.fix("SRCFIX"))
        e, new, head = self.queued("SRCFIX")
        self.assertEqual((e["effort"], new["effort"], new["route"], new["auto_fix"]),
                         ("xhigh", "xhigh", "source model" + CAP, 1))
        self.assertIn("effort=xhigh", head)

    def test_second_fix_of_xhigh_source_has_no_effort_suffix(self):
        self.ready()
        self.patch_src(effort="xhigh", auto_fix=1, model="opus")
        self.blocked(self.fix("SRCFIX"))
        e, new, _ = self.queued("SRCFIX")
        self.assertEqual((e["effort"], new["effort"], new["route"], new["auto_fix"]),
                         ("xhigh", "xhigh", "source model", 2))
        self.assertNotIn("effort+1", new["route"])

    def test_no_fix_row_ever_has_max_effort(self):
        self.ready()
        for i, (src, auto) in enumerate((s, a) for s in conveyor.EFFORTS for a in (None, 1)):
            with self.subTest(src=src, fix=2 if auto else 1):
                self.patch_src(effort=src, auto_fix=auto, model="opus")
                nid = f"SRCFIX{i}"
                self.blocked(self.fix(nid))
                e, new, head = self.queued(nid)
                self.assertEqual(new["auto_fix"], 2 if auto else 1)
                self.assertNotEqual(e["effort"], "max")
                self.assertNotEqual(new["effort"], "max")
                self.assertNotIn("effort=max", head)

    def test_series_cap_still_parks_at_three(self):
        self.ready()
        self.patch_src(auto_fix=2)  # n=3 > AUTOFIX_MAX
        self.blocked(self.fix("SRCFIX"))
        self.assertEqual((self.ev("autofix_queued"), self.entry()), ([], []))
        self.assertIn("series cap", self.ev("autofix_skipped")[-1]["reason"])
        self.assertEqual([e["reason"] for e in self.ev("series_park")], ["series_cap"])

    def test_an_effort_outside_efforts_is_refused_not_raised(self):
        self.ready()
        vals = ("ultra", "", "MAX", " high", None, 7, ["high"], *adversarial.HOSTILE_TEXT[:3])
        ap = self.state()

        def bad(v):
            i = vals.index(v)
            self.patch_src(effort=v, auto_fix=1)
            self.blocked(self.fix(f"SRCFIX{i}"), ap)
            self.assertEqual((self.entry(f"SRCFIX{i}"), self.ev("autofix_queued")), ([], []))
            self.assertFalse(self.prompt(f"SRCFIX{i}").exists())
        adversarial.each(self, vals, bad)
        b = json.loads((self.base / "backlog.json").read_text(encoding="utf-8"))
        self.assertEqual([s["id"] for s in (b["slices"] if isinstance(b, dict) else b) if "FIX" in s["id"]], [])


if __name__ == "__main__":
    unittest.main()
