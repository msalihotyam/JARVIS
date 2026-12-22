"""STUCKFIX1: PASS slices stop sticking on formal chain refusals (short sha, stack order, MINOR-only review)."""
import os
import time
import unittest

from tests import adversarial
from tests import test_conveyor as tc
from tests import test_conveyor_rebasegate as rg

conveyor = tc.conveyor
REFUSED = 'report needs exactly one "COMMIT: <40 hex>" line'


class ShortShaTests(tc.TestChain):
    TOK = None

    def src_ln(self):
        ln = super().src_ln()
        if self.TOK is not None:  # the source report names a prefix, not the full sha
            self.report("SRC", "PASS", extra=f"COMMIT: {self.TOK}\n")
        return ln

    def answer(self, tok, rc_out, dis=None):
        self.TOK = tok
        key = self.PIN + ("rev-parse", "--verify", "--quiet", f"{tok}^{{commit}}")
        dkey = self.PIN + ("rev-parse", f"--disambiguate={tok}")  # STUCKFIX1FIX F9: the prefix names one object
        dis = dis or ((0, rc_out[1]) if rc_out[0] == 0 else (1, ""))
        self.git.fail = {key: rc_out, dkey: dis, **{k: v for k, v in self.git.fail.items() if k not in (key, dkey)}}

    def resolved(self):
        return [e for e in self.events() if e.get("event") == "chain_sha_resolved"]

    def report_text(self):
        return (self.root / ".claude/worktrees/wt/build/reports/SRC.md").read_text(encoding="utf-8")

    def test_short_unique_sha_continues_with_event(self):
        tok = self.SHA[:9]
        self.answer(tok, (0, self.SHA + "\n"))
        why, ap = self.direct({})
        self.assertIsNone(why)
        self.assertEqual([x["id"] for x in ap["chain_slices"]], ["CLREV-SRC"])
        self.assertEqual([(e["short"], e["sha"]) for e in self.resolved()], [(tok, self.SHA)])
        self.assertIn(f"COMMIT: {tok}\n", self.report_text())  # the report is never rewritten
        self.assertNotIn(self.SHA, self.report_text())

    def test_ambiguous_prefix_refused_as_today(self):
        for out in ((128, ""), (0, "d" * 40 + "\n"), (0, f"{self.SHA}\n{self.SHA}\n")):
            with self.subTest(out=out):
                self.answer(self.SHA[:7], out)
                why, ap = self.direct({})
                self.assertEqual(why, REFUSED)
                self.assertNotIn("chain_slices", ap)
                self.assertEqual(self.resolved(), [])

    def test_non_commit_prefix_refused(self):
        for tok, out in ((self.SHA[:8], (128, "")), (self.SHA[:8], (0, "tree\n")), ("c" * 6, (0, self.SHA + "\n")),
                         ("C" * 8, (0, self.SHA + "\n"))):
            with self.subTest(tok=tok, out=out):
                self.answer(tok, out)
                self.assertEqual(self.direct({})[0], REFUSED)
                self.assertEqual(self.resolved(), [])

    def test_hostile_commit_values_are_refused(self):
        def check(v):
            self.TOK = str(v).replace("\n", " ").replace("\r", " ")
            why, ap = self.direct({})
            self.assertEqual(why, REFUSED)
            self.assertNotIn("chain_slices", ap)
        adversarial.each(self, adversarial.HOSTILE_TEXT[:25], check)
        self.assertEqual(self.resolved(), [])

    def test_checklist_refusal_unchanged(self):
        self.answer(self.SHA[:9], (0, self.SHA + "\n"))
        s = {"id": "SRC", "tier": "T1", "files": ["scripts/a.py"], **self.T2_CHAIN}
        self.git.fail.setdefault(self.PIN + ("rev-list",), (0, f"{self.SHA} {self.git.main}\n"))
        self.src_prompt(s)
        self.c.chain_pending = []
        ln, ap = {**self.src_ln(), "prompt": "prompts/NOPE.md"}, {}
        self.assertEqual(self.c.chain_step(s, ln, {}, ap, set()), "checklist: prompt unreadable")
        self.assertNotIn("chain_slices", ap)


class StackOrderRebaseTests(rg.TestRebaseGate):
    def src_prompt(self, s):  # the source prompt carries the Run: line the RB lane re-runs
        super().src_prompt(s)
        p = self.base / "prompts" / f"{s['id']}.md"
        p.write_text(p.read_text(encoding="utf-8") + rg.RUN + "\n", encoding="utf-8")

    def test_stack_order_refusal_queues_one_rb_lane_second_bounce_pages(self):
        s = {"id": "SRC", "tier": "T1", **self.T2_CHAIN, **self.STACK}
        lanes = self.stacked(sha_parent=self.S1)
        self.git.fail.setdefault(self.PIN + ("rev-list",), (0, f"{self.SHA} {self.git.main}\n"))
        self.src_prompt(s)
        self.backlog(s)
        self.touched = {"scripts/a.py"}
        ap = {}
        why = self.c.chain_step(s, self.src_ln(), lanes, ap, set())
        self.assertIn("is not the next stacked commit on", why)
        self.assertTrue(why.endswith("(STUCKFIX1: rebase_queued)"), why)
        self.assertIn("SRCRB", self.backlog_ids())
        self.assertEqual([e["id"] for e in self.kinds("rebase_queued")], ["SRCRB"])
        self.assertNotIn("chain_slices", ap)
        why = self.c.chain_step(s, self.src_ln(), lanes, ap, set())  # the same refusal again: bounce, page
        self.assertTrue(why.endswith("(STUCKFIX1: rebase_bounce)"), why)
        self.assertNotIn("SRCRBRB", self.backlog_ids())
        self.assertEqual([e["id"] for e in self.kinds("rebase_queued")], ["SRCRB"])
        self.assertEqual(len(self.kinds("rebase_bounce")), 1)
        self.assertTrue(any("SRC is stale again" in p for p in self.orch()))
        self.assertFalse(any("SRC is stale again" in p for p in self.pending()))  # PAGESPLIT1: never the phone
        self.assertEqual(self.git.pushes(), [])

    def test_stack_order_rebase_failure_stays_todays_refusal(self):
        s = {"id": "SRC", "tier": "T1", **self.T2_CHAIN, **self.STACK}
        self.c.rebase_member = lambda *a, **k: 1 / 0  # fail closed: the refusal text stays as today
        lanes = self.stacked(sha_parent=self.S1)
        self.src_prompt(s)
        self.backlog(s)
        why = self.c.chain_step(s, self.src_ln(), lanes, {}, set())
        self.assertNotIn("STUCKFIX1", why)
        self.assertNotIn("SRCRB", self.backlog_ids())


class AutoPolishTests(tc.TestChain):
    PROSE = "No BLOCKER or MAJOR issue found.\n"  # chain_minor_only refuses this PASS prose; the auto rule reads finding lines only
    MINOR = "F1 MINOR: jarvis/x.py:3 - nit - fix\nF2 NIT: jarvis/x.py:4 - style\n"

    def autos(self):
        return [e for e in self.events() if e.get("event") == "chain_polish_auto"]

    def test_minor_only_pass_review_continues_polish_gets_exactly_the_lines(self):
        want = ["- CLREV-SRC (auto, STUCKFIX1): F1 MINOR: jarvis/x.py:3 - nit - fix",
                "- CLREV-SRC (auto, STUCKFIX1): F2 NIT: jarvis/x.py:4 - style"]
        for _ in range(2):  # a later pass re-reads the same report: no duplicate line
            why, ap = self.u1(("jarvis/x.py",), self.PROSE + self.MINOR, tier="T2")
            self.assertIsNone(why)
            self.assertEqual([n["id"] for n in ap["chain_slices"]], ["INT-SRC"])
            self.assertEqual(self.polish(), want)
        self.assertEqual([(e["id"], e["count"]) for e in self.autos()], [("CLREV-SRC", 2)])

    def test_major_present_refused(self):
        for extra in ("F1 MAJOR: jarvis/x.py:3 - bad\n", "F1 MINOR: jarvis/x.py:3 - data loss\n",
                      "F1 BLOCKER: jarvis/x.py:3\n", "F1 minor: jarvis/x.py:3\n", "F1 MINOR: jarvis/x.py:3 ç\n"):
            with self.subTest(extra=extra):
                why, ap = self.u1(("jarvis/x.py",), self.PROSE + self.MINOR + extra, tier="T2")
                self.assertEqual(why, "CLREV-SRC report has a finding line")
                self.assertNotIn("chain_slices", ap)
                self.assertEqual(self.polish(), [])

    def test_minor_in_strict_path_refused(self):
        self.assertTrue(conveyor.api_lane_policy.strict("scripts/conveyor.py"))
        for extra in ("F1 MINOR: scripts/conveyor.py:3 - nit\n", "F1 NIT: `scripts/conveyor.py` style\n"):
            with self.subTest(extra=extra):
                why, ap = self.u1(("jarvis/x.py",), self.PROSE + extra, tier="T2")
                self.assertEqual(why, "CLREV-SRC report has a finding line")
                self.assertEqual(self.polish(), [])
        why, _ = self.u1(("scripts/a.py",), self.PROSE + self.MINOR, tier="T2")  # a strict slice keeps the stop
        self.assertEqual(why, "CLREV-SRC report has a finding line")
        self.assertEqual(self.polish(), [])

    def test_polish_write_error_refused(self):
        (self.root / "build" / "orch" / "POLISH.md").mkdir(parents=True)  # not a regular file
        why, ap = self.u1(("jarvis/x.py",), self.PROSE + self.MINOR, tier="T2")
        self.assertEqual(why, "build/orch/POLISH.md not writable")
        self.assertNotIn("chain_slices", ap)
        self.assertEqual(self.autos(), [])

    def test_polish_auto_reads_only_pass_and_never_raises(self):
        self.assertIsNone(conveyor.chain_polish_auto("STATUS: FAIL\n" + self.MINOR))
        self.assertIsNone(conveyor.chain_polish_auto("STATUS: PASS\nSTATUS: PASS\n" + self.MINOR))
        self.assertEqual(conveyor.chain_polish_auto("STATUS: PASS\n" + self.PROSE + self.MINOR),
                         [x for x in self.MINOR.splitlines()])
        adversarial.each(self, [*adversarial.HOSTILE_TEXT, *adversarial.HOSTILE_NUMBERS, None, b"x"],
                         lambda v: self.assertIn(type(conveyor.chain_polish_auto(v)), (list, type(None))))


class StuckFixReviewTests(ShortShaTests):
    """STUCKFIX1FIX: one test per review finding F1-F12 (CDX-STUCKFIX1 / STUCKFIX1 open issues)."""
    PROSE, MINOR = AutoPolishTests.PROSE, AutoPolishTests.MINOR
    REF = "CLREV-SRC report has a finding line"
    NW = "build/orch/POLISH.md not writable"

    def auto(self, body, files=("jarvis/x.py",)):
        return conveyor.chain_polish_auto("STATUS: PASS\n" + body, files)

    def refused(self, files, extra, tier="T2", why=None):
        got, ap = self.u1(files, extra, tier=tier)
        self.assertEqual(got, why or self.REF)
        self.assertNotIn("chain_slices", ap)
        self.assertEqual(self.polish(), [])

    def test_f1_grave_word_outside_a_finding_line_refused(self):
        for extra in ("Severity: MAJOR\n", "1. MAJOR: data corrupted\n", "No MAJOR issue found, but F3 is MAJOR\n"):
            with self.subTest(extra=extra):
                self.refused(("jarvis/x.py",), self.PROSE + extra + self.MINOR)
        for extra in ("No, major issues remain.\n", "no/major/issues/remain\n", "* No, critical issues found.\n",
                      "BLOCKERS: 2\n", "MAJOR_ issues\n", "Data-loss risk\n", "МAJOR: x\n", "MA​JOR: x\n"):
            with self.subTest(extra=extra):
                self.assertIsNone(self.auto(self.PROSE + extra + self.MINOR))
        self.assertEqual(self.auto(self.PROSE + "- No BLOCKER/MAJOR findings.\n" + self.MINOR), self.MINOR.splitlines())

    def test_f2_legacy_minor_path_checks_the_finding_location(self):
        self.refused(("jarvis/x.py",), "F1 MINOR: scripts/conveyor.py:3 - typo\n", tier="T1")
        self.assertIsNone(self.u1(("jarvis/x.py",), self.MINOR, tier="T1")[0])  # product-code MINOR still continues

    def test_f3_anchored_bare_and_ambiguous_paths_refused(self):
        self.assertTrue(conveyor.api_lane_policy.strict("jarvis/n6_gate.py"))
        files = ("jarvis/x.py", "scripts/conveyor.py", "jarvis/n6_gate.py")
        for loc in ("scripts/conveyor.py#L3", "scripts/conveyor.py:3-5", "scripts/conveyor.py:L3", "conveyor.py",
                    "conveyor.py:3", "jarvis/n6_gate.py:3-5", "n6_gate.py#L3", "C:\\dev\\scripts\\conveyor.py:3",
                    "README.md", "**jarvis/n6_gate.py**:3", "_jarvis/n6_gate.py_", "*n6_gate.py*", "jarvis/n6_gate.py:l3",
                    "jarvis/n6_gate.py:3..5", "jarvis/n6_gate.py@3", "jarvis/n6_gate.py=3", "jarvis/n6_gate.py|3",
                    "jarvis/n6_gate.py%3A3", "jarvis/n6_gate", "n6_gate", "jarvis.n6_gate", "n6_gate.check()",
                    "./n6_gate.py", "x/n6_gate.py", "jarvis/workers/tg.py:3", "jarvis/workers", "n6_gate.py!",
                    "n6_gate.py?"):
            with self.subTest(loc=loc):
                self.assertIsNone(self.auto(f"F1 MINOR: {loc} - nit\n", files))
        self.assertIsNone(self.auto("F1 MINOR: x.py:3 - nit\n", ("jarvis/x.py", "scripts/x.py")))  # ambiguous
        for loc in ("jarvis/x.py:3-5", "jarvis/x.py#L3", "x.py:L3"):
            with self.subTest(loc=loc):
                self.assertEqual(self.auto(f"F1 MINOR: {loc} - nit\n"), [f"F1 MINOR: {loc} - nit"])

    def test_f4_long_token_and_big_report_refused_fast(self):
        t = time.perf_counter()
        self.assertIsNone(self.auto("F1 MINOR: a" + ":1" * 25000 + "z - nit\n"))
        self.assertIsNone(self.auto(self.MINOR + "x" * conveyor.REPORT_PIN_MAX))
        self.assertTrue(conveyor.chain_loc_strict("F1 MINOR: " + "a" * 513))
        self.assertLess(time.perf_counter() - t, 3.0)

    def test_f5_control_characters_never_reach_polish(self):
        for c in ("\x00", "\x01", "\t", "\x1b", "\x7f"):
            with self.subTest(c=repr(c)):
                line = f"F1 MINOR: jarvis/x.py:3 a{c}b\n"
                self.assertIsNone(self.auto(self.PROSE + line))
                self.assertIsNone(conveyor.chain_minor_only("STATUS: PASS\n" + line))

    def test_f6_append_past_the_cap_refused(self):
        pol = self.root / "build" / "orch" / "POLISH.md"
        pol.parent.mkdir(parents=True)
        pol.write_bytes(b"- x\n" * ((conveyor.POLISH_READ_MAX - 8) // 4))  # real bytes: a sparse file is NUL
        size = pol.stat().st_size
        self.assertEqual(self.u1(("jarvis/x.py",), self.PROSE + self.MINOR, tier="T2")[0], self.NW)
        self.assertEqual(pol.stat().st_size, size)
        self.assertEqual(self.autos(), [])

    def test_f7_linked_parent_directory_refused(self):
        real = self.root / "elsewhere"
        real.mkdir()
        (self.root / "build").mkdir(exist_ok=True)
        link = self.root / "build" / "orch"
        try:
            os.symlink(real, link, target_is_directory=True)
        except OSError:
            try:
                import _winapi
                _winapi.CreateJunction(str(real), str(link))
            except Exception:
                self.skipTest("no symlink or junction")
        self.assertEqual(self.u1(("jarvis/x.py",), self.PROSE + self.MINOR, tier="T2")[0], self.NW)
        self.assertFalse((real / "POLISH.md").exists())

    def test_f8_review_report_may_name_a_unique_prefix(self):
        tok = self.SHA[:9]

        def run(rc_out):
            self.answer(tok, rc_out)
            self.TOK = None  # the source names the full sha; only the review names the prefix
            lanes = {"CLREV-SRC": self.step_ln("CLREV-SRC", extra=f"COMMIT: {tok}\nFINDINGS: none\n"),
                     "CDX-SRC": self.step_ln("CDX-SRC")}
            return self.direct(lanes, done=("CLREV-SRC", "CDX-SRC"))[0]
        self.assertEqual(run((128, "")), f"CLREV-SRC did not PASS naming {self.SHA[:7]}")
        self.assertIsNone(run((0, self.SHA + "\n")))
        for two in (f"COMMIT: {tok}\ncommit: {self.SHA}\n", f"COMMIT: {tok} COMMIT: {self.SHA}\n"):
            with self.subTest(two=two):  # a second COMMIT line in another case or after a Unicode break
                self.answer(tok, (0, self.SHA + "\n"))
                self.assertIsNone(self.c.chain_short_sha("STATUS: PASS\n" + two))

    def test_f9_transient_git_error_defers_and_prefix_must_be_unique(self):
        tok, text = self.SHA[:9], f"STATUS: PASS\nCOMMIT: {self.SHA[:9]}\n"
        self.answer(tok, (0, self.SHA + "\n"), dis=(0, f"{self.SHA}\n{tok}{'e' * 31}\n"))
        self.assertEqual(self.direct({})[0], REFUSED)  # a blob or tree shares the prefix: refused
        self.assertEqual(self.resolved(), [])
        for rc_out, dis in (((2, "fatal"), None), ((0, self.SHA + "\n"), (2, "fatal"))):
            with self.subTest(rc_out=rc_out, dis=dis):
                self.answer(tok, rc_out, dis)
                with self.assertRaises(RuntimeError):
                    self.c.chain_short_sha(text)
        self.c.cmd = lambda *a, **k: (_ for _ in ()).throw(TimeoutError("slow"))
        with self.assertRaises(OSError):
            self.c.chain_short_sha(text)

    def test_f10_event_failure_writes_nothing(self):
        orig = self.c.event

        def event(kind, **kw):
            if kind == "chain_polish_auto":
                raise OSError("events full")
            return orig(kind, **kw)
        self.c.event = event
        self.refused(("jarvis/x.py",), self.PROSE + self.MINOR, why=self.NW)

    def test_f11_another_writer_holds_the_lock(self):
        orch = self.root / "build" / "orch"
        orch.mkdir(parents=True)
        (orch / "POLISH.md.lock").write_bytes(b"")
        self.refused(("jarvis/x.py",), self.PROSE + self.MINOR, why=self.NW)
        self.assertTrue((orch / "POLISH.md.lock").exists())  # another writer's lock is never removed
        (orch / "POLISH.md.lock").unlink()
        self.assertIsNone(self.u1(("jarvis/x.py",), self.PROSE + self.MINOR, tier="T2")[0])
        self.assertFalse((orch / "POLISH.md.lock").exists())  # our own lock is released

    def test_f12_strict_finding_location_refused_on_both_paths(self):
        for f in ("jarvis/n6_gate.py", "jarvis/workers/a.py"):
            with self.subTest(f=f):
                self.assertTrue(conveyor.api_lane_policy.strict(f))
                self.refused((f,), f"F1 MINOR: {f}:3 - nit\n", tier="T1")
                self.refused((f,), self.PROSE + f"F1 MINOR: {f.rsplit('/', 1)[1]}:3 - nit\n")
                for loc in (f.rsplit(".", 1)[0], f.rsplit("/", 1)[1].split(".")[0], f"**{f}**:3"):
                    with self.subTest(loc=loc):  # no extension, bare stem, emphasis
                        self.assertIsNone(self.auto(f"F1 MINOR: {loc} - nit\n", ("jarvis/x.py", f)))

    def autos(self):
        return [e for e in self.events() if e.get("event") == "chain_polish_auto"]


OWN = (ShortShaTests, StackOrderRebaseTests, AutoPolishTests, StuckFixReviewTests)


def load_tests(loader, tests, pattern):  # the harness classes' inherited tests run in their own modules
    return unittest.TestSuite(c(n) for c in OWN for n in loader.getTestCaseNames(c) if n in vars(c))


if __name__ == "__main__":
    unittest.main()
