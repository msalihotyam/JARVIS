"""TEKINC1: one review by the provider opposite the writer for in-scope T1 product slices, sampled."""
import json
import os
import stat
from unittest import mock

from tests import adversarial
from tests import test_conveyor as tc

conveyor = tc.conveyor
FULL = ["CLREV", "CDX", "INT"]
LANDED = "d" * 40


class TestTekinc(tc.TestChain):
    CDXPICK = tc.TestChain.REVPICK + "CODEX RUN: rc=0 calls=1\n"

    def setUp(self):
        super().setUp()
        self.pace(train=False)
        self.orch = self.root / "build" / "orch"
        self.orch.mkdir(parents=True, exist_ok=True)

    def pace(self, **kw):
        (self.base / "pace.json").write_text(json.dumps({"prescreen": False, **kw}), encoding="utf-8")

    def run_step(self, ap, sid="SRC", files=("jarvis/x.py",), worker=None, lanes=None, **kw):
        s = {"id": sid, "tier": "T1", "files": list(files), "chain": list(FULL), **kw}
        self.commit(tuple(files))
        self.git.fail.setdefault(self.PIN + ("rev-list",), (0, f"{self.SHA} {self.git.main}\n"))
        self.src_prompt(s)
        self.c.chain_pending = []
        ln = self.src_ln()
        if worker:
            ln["worker"] = worker
        return self.c.chain_step(s, ln, lanes or {}, ap, set())

    def made(self, ap):
        return [x["id"] for x in ap.get("chain_slices", [])]

    def rec(self, ap, sid="SRC"):
        return ap["chain"][f"{sid}@{self.SHA}"]

    def step_ln(self, name):
        self.report(name, "PASS", extra=self.CDXPICK if name.startswith("CDX-") else self.REVPICK)
        return {"finished": True, "status": "PASS", "base": self.git.main,
                "report": str(self.root / ".claude/worktrees/wt/build/reports" / f"{name}.md")}

    def double(self, ap, sid="SRC", **kw):
        self.assertIsNone(self.run_step(ap, sid, **kw))
        self.assertEqual(self.made(ap)[-1], f"CLREV-{sid}")
        self.assertNotIn("tekinc", self.rec(ap, sid))

    # acceptance 2: the provider opposite the writer
    def test_claude_writer_gets_one_cdx_review(self):
        ap = {}
        self.assertIsNone(self.run_step(ap))
        self.assertEqual(self.made(ap), ["CDX-SRC"])
        tk = self.rec(ap)["tekinc"]
        self.assertEqual((tk["reviewer"], tk["n"], tk["sample"], ap["tekinc_count"]), ("CDX", 1, False, 1))

    def test_codex_writer_gets_one_clrev_review_and_others_keep_double(self):
        ap = {}
        self.assertIsNone(self.run_step(ap, worker="codex"))
        self.assertEqual(self.made(ap), ["CLREV-SRC"])
        self.assertEqual(self.rec(ap)["tekinc"]["reviewer"], "CLREV")
        self.double({}, "S2", worker="jules")

    # acceptance 1 / negative 1: a gate, identity, brain, Telegram, card/approval or infra file keeps double review
    def test_out_of_scope_file_keeps_double_review(self):
        bad = ["jarvis/face/wire.py", "jarvis/face/net_server.py", "jarvis/face/pair_code.py", "jarvis/keystore.py",
               "jarvis/face/devices.py", "jarvis/brain_zz.py", "jarvis/talk_tg_bot.py", "jarvis/telegram_x.py",
               "jarvis/talk_redact.py", "jarvis/x_card.py", "jarvis/approvals.py", "scripts/a.py",
               ".github/w.yml", "tests/adversarial.py", "scripts/test_durations.d/X.json", "data/x.py"]
        for i, f in enumerate(bad):
            with self.subTest(f):
                self.double({}, f"S{i}", files=("jarvis/x.py", f))

    def test_scope_refuses_other_tiers_chains_stacks_and_bad_input(self):
        s = {"id": "S", "tier": "T1", "files": ["jarvis/x.py"], "chain": list(FULL)}
        self.assertTrue(conveyor.tekinc_scope(s, ["jarvis/x.py"]))
        for bad in ({"tier": "T3"}, {"tier": "T0"}, {"tier": None}, {"chain": ["CLREV", "INT"]}, {"stack": "X"}, {"files": [7]},
                    {"files": []}, {"id": None}, {"files": None}):
            with self.subTest(bad):
                self.assertFalse(conveyor.tekinc_scope({**s, **bad}, [] if "files" in bad else ["jarvis/x.py"]))
        self.assertIsNone(conveyor.tekinc_reviewer(s, {"worker": "api"}))

    # negative 2: FIX / -PS / redo keep the chain
    def test_fix_ps_and_redo_slices_unchanged(self):
        for sid in ("SRCFIX", "SRC-PS", "SRCREDO"):  # TEKINC1PSFIX F6: each must reach CLREV
            with self.subTest(sid):
                self.double({}, sid)
        ap = {}
        self.assertEqual(self.run_step(ap, "SRC-AFX"), "an INT, CLREV, CDX or AFX lane is never chained")
        self.assertEqual(self.made(ap), [])

    # TEKINC1PSFIX F7: a granted path is checked in its canonical form too
    def test_scope_normalizes_granted_paths(self):
        s = {"id": "S", "tier": "T1", "chain": list(FULL)}
        self.assertTrue(conveyor.tekinc_scope({**s, "files": ["jarvis/y.py"]}, ["jarvis/x.py"]))
        for p in ("tests//adversarial.py", "./scripts/x.py", "jarvis/../scripts/x.py", "/scripts/x.py",
                  "jarvis\\..\\data\\x.py", "../x.py", "jarvis//face//wire.py"):
            with self.subTest(p):
                self.assertFalse(conveyor.tekinc_scope({**s, "files": [p]}, ["jarvis/x.py"]))

    # negative 3: tekinc_off
    def test_off_switch_is_read_per_decision(self):
        (self.orch / "tekinc_off").write_text("", encoding="utf-8")
        self.double({}, "S1")
        self.double({}, "S2", worker="codex")
        (self.orch / "tekinc_off").unlink()
        ap = {}
        self.assertIsNone(self.run_step(ap, "S3"))
        self.assertEqual(self.made(ap), ["CDX-S3"])

    # GIRDI / negative 4: a corrupt tekinc.jsonl turns the trial off and dispatch proceeds
    def test_corrupt_jsonl_turns_trial_off(self):
        bad = ["{", "NaN", '{"missed_blocker": NaN}', '{"missed_major": Infinity}', "[1]", '"x"',
               '{"missed_major": true}', '{"missed_minor": -1}', '{"missed_blocker": 1.0}', adversarial.deep_json()]
        for i, line in enumerate(bad):
            with self.subTest(i):
                (self.orch / "tekinc.jsonl").write_text('{"slice": "A"}\n' + line + "\n", encoding="utf-8")
                on, why = conveyor.tekinc_state(self.root)
                self.assertEqual((on, why), (False, "tekinc.jsonl corrupt: 1 bad line(s) skipped"))
                self.double({}, f"S{i}")
        (self.orch / "tekinc.jsonl").write_bytes(b'{"slice": "A"}\n\xff\n')
        self.assertFalse(conveyor.tekinc_state(self.root)[0])
        self.double({}, "SB")

    # TEKINC1PSFIX F1/F2/F9/F10: lines that would hide a recorded miss are bad lines
    def test_hiding_lines_are_bad(self):
        big = "9" * 4300
        bad = ['{"slice": "B", "missed_blocker": 1, "missed_blocker": 0}', '{"slice": "B", "slice": "C"}',
               '{"slice": "B", "missed_blocker": %s}' % big, '{"slice": "B", "missed_major": 1001}', "{}",
               '{"missed_blocker": 0}', '{"slice": 7}', '{"slice": null}',
               '{"slice": "B"}\x0b{"slice": "C", "missed_blocker": 1}']
        for i, line in enumerate(bad):
            with self.subTest(i):
                (self.orch / "tekinc.jsonl").write_text('{"slice": "A"}\n' + line + "\n", encoding="utf-8")
                self.assertEqual(conveyor.tekinc_state(self.root),
                                 (False, "tekinc.jsonl corrupt: 1 bad line(s) skipped"))
        (self.orch / "tekinc.jsonl").write_text(('{"slice": "B", "missed_blocker": %s}\n' % big) * 2,
                                               encoding="utf-8")
        self.assertEqual(conveyor.tekinc_state(self.root), (False, "tekinc.jsonl corrupt: 2 bad line(s) skipped"))
        (self.orch / "tekinc.jsonl").write_text("{}\n" * 20 + '{"slice": "B", "missed_blocker": 1}\n',
                                               encoding="utf-8")
        self.assertFalse(conveyor.tekinc_state(self.root)[0])
        (self.orch / "tekinc.jsonl").write_text(
            '{"slice": "A B", "missed_minor": 1000}\r\n{"slice": "C"}\n', encoding="utf-8")
        self.assertEqual(conveyor.tekinc_state(self.root), (True, "2 sampled rows"))

    def test_oversized_jsonl_turns_trial_off(self):
        p = self.orch / "tekinc.jsonl"
        p.write_bytes(b"")
        os.truncate(p, conveyor.TEKINC_MAX + 1)
        self.assertEqual(conveyor.tekinc_state(self.root), (False, "tekinc.jsonl over 1 MiB"))
        self.double({})

    def test_unknown_keys_and_blank_lines_are_ignored(self):
        (self.orch / "tekinc.jsonl").write_text(
            '{"slice": "A", "zz": [1], "missed_blocker": 0, "missed_major": null}\n\n   \n', encoding="utf-8")
        self.assertEqual(conveyor.tekinc_state(self.root), (True, "1 sampled rows"))

    # acceptance 4: auto-stop over the first 20 sampled rows, evented once
    def test_auto_stop(self):
        def rows(*r):
            (self.orch / "tekinc.jsonl").write_text("".join(json.dumps({"slice": "A", **x}) + "\n" for x in r),
                                                    encoding="utf-8")
        z = {"missed_blocker": 0, "missed_major": 0, "missed_minor": 3}
        rows(z, {"missed_major": 1})
        self.assertTrue(conveyor.tekinc_state(self.root)[0])
        rows(*[z] * 20, {"missed_blocker": 5})
        self.assertTrue(conveyor.tekinc_state(self.root)[0])
        rows(z, {"missed_major": 1}, {"missed_major": 1})
        self.assertFalse(conveyor.tekinc_state(self.root)[0])
        rows(*[{"missed_blocker": 1000}] * 20)
        self.assertEqual(conveyor.tekinc_state(self.root),
                         (False, "auto-stop: missed_blocker=20000 missed_major=0 in the first 20 sampled rows"))
        rows(z, {"missed_blocker": 1})
        ap = {}
        self.double(ap, "S1")
        self.double(ap, "S2")
        e = self.ev("tekinc_off")
        self.assertEqual(len(e), 1, e)
        self.assertIn("auto-stop: missed_blocker=1", e[0]["reason"])

    # acceptance 3 / negative 5: every 4th in-scope slice is sampled; the counter skips out-of-scope slices
    def test_fourth_in_scope_slice_is_sampled(self):
        ap = {}
        for i in range(1, 5):
            self.assertIsNone(self.run_step(ap, f"S{i}"))
            if i == 2:
                self.double(ap, "OUT", files=("jarvis/face/wire.py",))
        self.assertEqual(ap["tekinc_count"], 4)
        self.assertEqual([self.rec(ap, f"S{i}")["tekinc"]["sample"] for i in range(1, 5)],
                         [False, False, False, True])
        self.assertFalse((self.orch / "tekinc.jsonl").exists())  # never a gate: nothing before the train

    def test_single_pass_goes_to_int_with_trial_g3_and_the_record_outlives_the_switch(self):
        ap = {}
        self.assertIsNone(self.run_step(ap))
        (self.orch / "tekinc_off").write_text("", encoding="utf-8")  # race: switched off mid-chain
        self.assertIsNone(self.run_step(ap, lanes={"CDX-SRC": self.step_ln("CDX-SRC")}))
        self.assertEqual(self.made(ap), ["CDX-SRC", "INT-SRC"])
        r = self.rec(ap)
        self.assertEqual(r["steps"], ["CDX-SRC", "INT-SRC"])
        self.assertIn("single CDX review (TEKINC1 trial)", r["g3"])
        self.assertEqual(r["tekinc"]["reviewer"], "CDX")
        self.double(ap, "S2")  # the next slice is back on double review

    def test_train_ready_after_one_review(self):
        self.pace(train=True)
        ap = {}
        self.assertIsNone(self.run_step(ap, worker="codex"))
        self.assertIsNone(self.run_step(ap, worker="codex", lanes={"CLREV-SRC": self.step_ln("CLREV-SRC")}))
        self.assertEqual([m["key"] for m in ap["train_ready"]], [f"SRC@{self.SHA}"])

    def sampled(self, **tk):
        return {"chain": {f"SRC@{self.SHA}": {"steps": ["CDX-SRC", "INT-SRC"], "at": 1, "tekinc": {
            "reviewer": "CDX", "n": 4, "sample": True, "files": ["jarvis/x.py"], **tk}}}}

    def test_sample_gets_second_review_only_after_landing(self):
        self.pace(train=True)
        ap = self.sampled()
        self.assertIsNone(self.run_step(ap))  # not landed yet: nothing
        self.assertEqual(self.made(ap), [])
        (self.orch / "tekinc.jsonl").write_text('{"slice": "OLD"}', encoding="utf-8")  # no trailing newline
        ap = self.sampled(landed=LANDED)
        self.assertIsNone(self.run_step(ap))
        self.assertEqual(self.made(ap), ["CLREV-SRC"])
        self.assertEqual(ap["chain_slices"][0]["depends_on"], ["SRC"])
        r = self.rec(ap)
        self.assertEqual((r["steps"], r["tekinc"]["second"]), (["CDX-SRC", "INT-SRC"], "CLREV-SRC"))
        lines = (self.orch / "tekinc.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(x) for x in lines], [{"slice": "OLD"}, {
            "slice": "SRC", "sha": self.SHA, "reviewer": "CDX", "second": "CLREV", "missed_blocker": None, "missed_major": None,
            "missed_minor": None}])
        self.assertEqual(conveyor.tekinc_state(self.root), (True, "2 sampled rows"))
        self.assertIsNone(self.run_step(ap))  # once only
        self.assertEqual((self.made(ap), len(lines)), (["CLREV-SRC"],
                         len((self.orch / "tekinc.jsonl").read_text(encoding="utf-8").splitlines())))

    def test_unsampled_or_malformed_records(self):
        ap = self.sampled(landed=LANDED, sample=False)
        self.assertIsNone(self.run_step(ap))
        self.assertEqual(self.made(ap), [])
        ap = self.sampled(landed=LANDED, files="jarvis/x.py")
        self.assertIsNone(self.run_step(ap))
        self.assertEqual(self.made(ap), [])
        for bad in ("x", {"reviewer": "INT"}, [], {"reviewer": ["CDX"]}, {"reviewer": {"CDX": 1}}):  # F8
            with self.subTest(bad):
                ap = {"chain": {f"SRC@{self.SHA}": {"steps": ["CDX-SRC"], "at": 1, "tekinc": bad}}}
                self.assertEqual(self.run_step(ap), f"malformed chain record SRC@{self.SHA}")

    def test_sample_row_not_writable_is_refused(self):
        (self.orch / "tekinc.jsonl").mkdir()
        ap = self.sampled(landed=LANDED)
        self.assertEqual(self.run_step(ap), "build/orch/tekinc.jsonl not writable")
        self.assertNotIn("second", self.rec(ap)["tekinc"])

    # TEKINC1PSFIX F5: a link (or any non-regular file) is never written through
    def test_sample_row_symlink_is_refused(self):
        tj = self.orch / "tekinc.jsonl"
        tj.write_text('{"slice": "OLD"}\n', encoding="utf-8")
        real = conveyor.Path.lstat

        def lstat(p, *a, **k):
            return os.stat_result((stat.S_IFLNK | 0o777,) + (0,) * 9) if p.name == "tekinc.jsonl" else real(p, *a, **k)
        ap = self.sampled(landed=LANDED)
        with mock.patch.object(conveyor.Path, "lstat", lstat):
            self.assertEqual(self.run_step(ap), "build/orch/tekinc.jsonl not writable")
        self.assertNotIn("second", self.rec(ap)["tekinc"])
        self.assertEqual(tj.read_text(encoding="utf-8"), '{"slice": "OLD"}\n')

    # TEKINC1PSFIX F4: a retried pass (prompt write failed, or the record was lost) writes one row
    def test_sample_row_written_once_across_retries(self):
        ap = self.sampled(landed=LANDED)
        with mock.patch.object(self.c, "write_atomic", return_value=False):
            with self.assertRaises(OSError):
                self.run_step(ap)
        self.assertFalse((self.orch / "tekinc.jsonl").exists())
        for _ in range(2):  # the second pass stands for a pass whose autopilot.json save was lost
            ap = self.sampled(landed=LANDED)
            self.assertIsNone(self.run_step(ap))
            self.assertEqual(self.rec(ap)["tekinc"]["second"], "CLREV-SRC")
        self.assertEqual(conveyor.tekinc_state(self.root), (True, "1 sampled rows"))

    # TEKINC1PSFIX F3: with the train off a sample lands by its own INT, which never stamps "landed"
    def test_train_off_int_drops_the_sample(self):
        tk = {"reviewer": "CDX", "n": 4, "sample": True, "files": ["jarvis/x.py"]}
        ap = {"chain": {f"SRC@{self.SHA}": {"steps": ["CDX-SRC"], "at": 1, "tekinc": dict(tk)}}}
        self.assertIsNone(self.run_step(ap, lanes={"CDX-SRC": self.step_ln("CDX-SRC")}))
        self.assertEqual(self.made(ap), ["INT-SRC"])
        self.assertEqual(self.rec(ap)["tekinc"], dict(tk, sample=False, dropped="train off"))
        self.pace(train=True)
        ap = {"chain": {f"SRC@{self.SHA}": {"steps": ["CDX-SRC"], "at": 1, "tekinc": dict(tk)}}}
        self.assertIsNone(self.run_step(ap, lanes={"CDX-SRC": self.step_ln("CDX-SRC")}))
        self.assertIs(self.rec(ap)["tekinc"]["sample"], True)


for _n in dir(tc.TestChain):  # run only the TEKINC1 rows here; TestChain runs in tests.test_conveyor
    if _n.startswith("test") and _n not in vars(TestTekinc):
        setattr(TestTekinc, _n, None)
