"""CHAINEFF1: an auto FIX keeps the effort of its source, at most high; pace.json chain_effort FIX sets it."""

import json
import unittest

import tests.test_conveyor as tc
from tests import adversarial

conveyor = tc.conveyor
SET = "; effort from chain_effort"
CAP = "; effort capped at high"


class TestAutoFixEffort(tc.TestReviewAutoFix):
    """FIX 1 and FIX 2 keep the source effort, at most high; a setting wins; the cap still parks."""

    def fix(self, nid):
        return f"F1 MAJOR the gate is open\nFIX SLICE: {nid} - close the gate\n"

    def queued(self, nid):
        [e] = [e for e in self.ev("autofix_queued") if e["id"] == nid]
        [new] = self.entry(nid)
        head = self.prompt(nid).read_text(encoding="utf-8").split("\n", 1)[0]
        return e, new, head

    def test_two_reviews_on_one_series_keep_the_level_on_the_second_fix(self):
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
                         {"src": "SRC", "id": "SRCFIX2", "model": "opus", "effort": "medium",
                          "route": "escalated after BLOCKED", "auto_fix": 2})
        self.assertEqual((new2["model"], new2["effort"], new2["route"], new2["series"], new2["auto_fix"]),
                         ("opus", "medium", "escalated after BLOCKED", "SRC", 2))
        self.assertIn("model=opus effort=medium", head2)
        self.assertIsNone(conveyor.check_header(head2)[1])

    def test_each_level_is_kept_on_the_second_fix_and_caps_at_high(self):
        self.ready()
        for i, (src, want, note) in enumerate((("medium", "medium", ""), ("high", "high", ""),
                                               ("xhigh", "high", CAP), ("max", "high", CAP))):
            with self.subTest(src=src):
                self.patch_src(effort=src, auto_fix=1, model="opus")  # the source is FIX 1 (n=2)
                nid = f"SRCFIX{i}"
                self.blocked(self.fix(nid))
                e, new, head = self.queued(nid)
                self.assertEqual((e["effort"], new["effort"], new["model"], new["auto_fix"]), (want, want, "opus", 2))
                self.assertEqual((e["route"], new["route"]), ("source model" + note,) * 2)
                self.assertIn(f"effort={want}", head)

    def test_first_fix_caps_a_max_source_at_high(self):
        self.ready()
        self.patch_src(effort="max", model="opus")
        self.blocked(self.fix("SRCFIX"))
        e, new, head = self.queued("SRCFIX")
        self.assertEqual((e["effort"], new["effort"], new["route"], new["auto_fix"]),
                         ("high", "high", "source model" + CAP, 1))
        self.assertIn("effort=high", head)

    def test_second_fix_of_xhigh_source_has_no_effort_suffix(self):
        self.ready()
        self.patch_src(effort="xhigh", auto_fix=1, model="opus")
        self.blocked(self.fix("SRCFIX"))
        e, new, _ = self.queued("SRCFIX")
        self.assertEqual((e["effort"], new["effort"], new["route"], new["auto_fix"]),
                         ("high", "high", "source model" + CAP, 2))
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

    def test_a_chain_effort_fix_setting_wins_on_every_source_level(self):
        self.ready()
        self.chain_effort({"FIX": "xhigh"})
        for i, src in enumerate(conveyor.EFFORTS):
            with self.subTest(src=src):
                self.patch_src(effort=src, model="opus")
                nid = f"SRCFIX{i}"
                self.blocked(self.fix(nid))
                e, new, head = self.queued(nid)
                self.assertEqual((e["effort"], new["effort"], new["route"]), ("xhigh", "xhigh", "source model" + SET))
                self.assertIn("effort=xhigh", head)

    def test_the_setting_does_not_rescue_a_source_with_an_unknown_effort(self):
        self.ready()
        self.chain_effort({"FIX": "high"})
        self.patch_src(effort="ultra")
        self.blocked(self.fix("SRCFIX"))
        self.assertEqual((self.entry("SRCFIX"), self.ev("autofix_queued")), ([], []))
        self.assertFalse(self.prompt("SRCFIX").exists())
        self.assertEqual(self.c.fix_effort("ultra"), ("ultra", ""))

    def chain_effort(self, conf):
        """Set pace.json chain_effort (None: remove it), the other keys stay."""
        f = self.base / "pace.json"
        cfg = json.loads(f.read_text(encoding="utf-8"))
        cfg.pop("chain_effort", None)
        f.write_text(json.dumps(cfg if conf is None else {**cfg, "chain_effort": conf}), encoding="utf-8")

    def test_defaults_of_the_chain_steps_without_the_key(self):
        for step, tier, done, want in (("CLREV", "T1", (), ("sonnet", "high")), ("CLREV", "T2", (), ("opus", "high")),
                                       ("CDX", "T2", ("CLREV-SRC",), ("sonnet", "medium")),
                                       ("INT", "T2", ("CLREV-SRC", "CDX-SRC"), ("sonnet", "medium"))):
            with self.subTest(step=step, tier=tier):
                m, e, _, head = self.routed(step, tier, done=done)
                self.assertEqual((m, e), want)
                self.assertIn(f" model={m} effort={e} ", head)
                self.prompt(f"{step}-SRC").unlink()

    def test_a_setting_changes_only_its_step_and_never_the_model(self):
        self.chain_effort({"CLREV": "medium", "CDX": "xhigh", "INT": "high"})
        for step, done, want in (("CLREV", (), ("opus", "medium")), ("CDX", ("CLREV-SRC",), ("sonnet", "xhigh")),
                                 ("INT", ("CLREV-SRC", "CDX-SRC"), ("sonnet", "high"))):
            with self.subTest(step=step):
                m, e, _, head = self.routed(step, "T2", done=done)
                self.assertEqual((m, e), want)
                self.assertIn(f" model={m} effort={e} ", head)

    def test_a_train_int_takes_the_int_setting(self):
        self.git.fail[("git", "diff-tree")] = (0, "diff --git a/x b/x\n+x\n")
        for conf, want in ((None, "medium"), ({"INT": "high"}, "high")):
            with self.subTest(conf=conf):
                self.chain_effort(conf)
                self.c.chain_pending = []
                ap = {"train_ready": [tc.TestTrainHold.mem("A", 1, ["scripts/a.py"], 1)]}
                self.c.chain_train({}, ap, set())
                new = ap["chain_slices"][-1]
                self.assertEqual((new["model"], new["effort"]), ("sonnet", want))
                p = self.prompt(new["id"])
                self.assertIn(f" model=sonnet effort={want} ", p.read_text(encoding="utf-8").split("\n", 1)[0])
                p.unlink()

    def bad(self, conf, named, good=None):
        """The bad entry counts as absent, one event names it over two passes, the good one stays."""
        self.chain_effort(conf)
        self.c.pass_once()
        self.t += 60
        self.c.pass_once()
        (ev,) = self.ev("chain_effort_invalid")
        self.assertEqual(ev["error"], f"default used: {named}")
        self.assertEqual(self.c.chain_effort(), good or {})
        self.assertIsNone(self.c.load_pace()[1])  # the pace file itself stays valid

    def test_bad_entry_unknown_step(self):
        self.bad({"REBASE": "high", "CDX": "high"}, "'REBASE': 'high'", {"CDX": "high"})

    def test_bad_entry_unknown_level(self):
        self.bad({"CLREV": "low", "CDX": "high"}, "'CLREV': 'low'", {"CDX": "high"})

    def test_bad_entry_max(self):
        self.bad({"FIX": "max", "CDX": "high"}, "'FIX': 'max'", {"CDX": "high"})

    def test_bad_entry_wrong_type(self):
        self.bad({"INT": 3, "FIX": ["high"], "CLREV": None, "CDX": "high"},
                 "'INT': int, 'FIX': list, 'CLREV': NoneType", {"CDX": "high"})

    def test_bad_value_that_is_not_an_object(self):
        self.bad(["high"], "not an object (list)")

    def test_a_bad_entry_is_named_again_after_it_was_repaired(self):
        for conf in ({"CDX": "max"}, {"CDX": "high"}, {"CDX": "max"}):
            self.chain_effort(conf)
            self.c.pass_once()
            self.t += 60
        self.assertEqual(len(self.ev("chain_effort_invalid")), 2)

    def test_a_file_changed_between_two_passes_works_without_a_restart(self):
        self.chain_effort({"CLREV": "medium"})
        self.start(**self.T2_CHAIN)
        self.finish("SRC", "PASS", extra=self.PICK)
        self.assertTrue(self.prompt("CLREV-SRC").read_text(encoding="utf-8").startswith(
            "@jarvis lane=CLREV-SRC model=opus effort=medium "))
        self.chain_effort({"CDX": "high"})  # the same Conveyor object goes on
        self.finish("CLREV-SRC", "PASS", extra=self.REVPICK)
        self.assertTrue(self.prompt("CDX-SRC").read_text(encoding="utf-8").startswith(
            "@jarvis lane=CDX-SRC model=sonnet effort=high "))
        calls = {c[2]: c[4:7] for c in self.fake.bg_calls()}
        self.assertEqual((calls["CLREV-SRC"], calls["CDX-SRC"]),
                         (["opus", "--effort", "medium"], ["sonnet", "--effort", "high"]))
        self.assertEqual([(e["lane"], e["model"], e["effort"]) for e in self.ev("dispatch") if e["lane"] != "SRC"],
                         [("CLREV-SRC", "opus", "medium"), ("CDX-SRC", "sonnet", "high")])

    def test_no_setting_gives_max_on_any_step(self):
        self.chain_effort(dict.fromkeys(conveyor.CHAIN_EFFORT_STEPS, "max"))
        self.assertEqual(self.c.chain_effort(), {})
        for step, done in (("CLREV", ()), ("CDX", ("CLREV-SRC",)), ("INT", ("CLREV-SRC", "CDX-SRC"))):
            self.assertNotEqual(self.routed(step, "T2", done=done)[1], "max")
        self.assertEqual([self.c.fix_effort(e)[0] for e in conveyor.EFFORTS],
                         ["medium", "high", "high", "high"])
        self.assertEqual([conveyor.cap_effort(e) for e in conveyor.EFFORTS],
                         ["medium", "high", "xhigh", "xhigh"])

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
