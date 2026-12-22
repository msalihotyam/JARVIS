"""CONVPACK2 PART 2: a test grant (`impact`) is not a lock."""
import json

from tests import test_conveyor as tc

conveyor = tc.conveyor
setUpModule = tc.setUpModule
T = "tests/test_x.py"


class TestImpactShape(tc.Base):
    def check(self, impact, files=("scripts/a.py", T)):
        return conveyor.validate_slice({"id": "A", "model": "sonnet", "effort": "medium", "tier": "T1",
                                        "prompt": "p.md", "files": list(files), "impact": impact})

    def test_valid_impact(self):
        self.assertFalse(self.check([T]))
        self.assertFalse(self.check([]))

    def test_neg_impact_outside_files_refused(self):
        self.assertEqual(self.check(["tests/test_y.py"]), "bad impact: tests/test_y.py is not in files")

    def test_neg_non_test_impact_refused(self):
        self.assertEqual(self.check(["scripts/a.py"]), "bad impact: scripts/a.py is not a test path")
        up = "tests/../scripts/a.py"
        self.assertEqual(self.check([up], files=[up]), f"bad impact: {up} is not a test path")

    def test_neg_duplicate_or_non_string_impact_refused(self):
        self.assertEqual(self.check([T, T]), "bad impact: a path twice")
        for bad in ([1], [None], T, {T: 1}, None):
            with self.subTest(bad=bad):
                self.assertEqual(self.check(bad), "bad impact: not a list of paths")


class TestSoftGrant(tc.Base):
    A = {"id": "A", "files": ["scripts/a.py", T], "impact": [T]}

    def test_impact_overlap_does_not_hold(self):
        self.backlog(self.A, {"id": "B", "files": ["scripts/b.py", T], "impact": [T]},
                     {"id": "C", "files": [T]})  # C owns it: files minus impact on both sides
        self.c.pass_once()
        self.assertEqual(sorted(self.fake.bg_names()), ["A", "B", "C"])
        self.assertEqual(self.lanes()["A"]["files"], ["scripts/a.py", T])  # the grant itself is not narrowed
        self.assertEqual(self.lanes()["A"]["impact"], [T])
        self.assertNotIn("impact", self.lanes()["C"])

    def test_neg_owned_file_still_locks(self):
        self.backlog(self.A, {"id": "B", "files": ["scripts/a.py", T], "impact": [T]})
        self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["A"])
        self.assertEqual(self.view()["B"], "overlap")

    def test_neg_old_lane_record_locks_all(self):
        self.backlog(self.A)
        self.c.pass_once()
        lanes = self.lanes()
        del lanes["A"]["impact"]  # a lane that was started before CONVPACK2
        self.c.state_file.write_text(json.dumps(lanes), encoding="utf-8")
        self.backlog(self.A, {"id": "B", "files": [T]})
        self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["A"])
        lanes = self.lanes()
        lanes["A"]["impact"] = [T]
        self.c.state_file.write_text(json.dumps(lanes), encoding="utf-8")
        self.c.pass_once()
        self.assertEqual(self.fake.bg_names(), ["A", "B"])
