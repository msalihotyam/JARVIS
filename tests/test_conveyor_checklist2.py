"""KONTROLLISTE2: chain_step refuses the first review step until the source report answers its checklist."""
import threading
import unittest
from pathlib import Path

from tests import adversarial
from tests import test_conveyor as tc

conveyor = tc.conveyor
checklist = conveyor.checklist  # the module chain_step calls

ITEMS = tuple(checklist.Item(i, ("scripts/*.py",), f"check {i}", "LESSONS") for i in ("CK01", "CK05"))
KONTROL = "@jarvis lane=SRC model=sonnet effort=medium base=x\nTASK SRC\n\n" + checklist.block(ITEMS) + "\n"
OLD = "@jarvis lane=SRC model=sonnet effort=medium base=x\nTASK SRC\nbody\n"
GOOD = "CHECKLIST: CK01 OK, CK05 NA (no byte path here)\nÖZDENETİM:\n  GİRDİ: x\n"
BAD = "CHECKLIST: CK01 OK\nÖZDENETİM:\n"


class TestChecklistChainGate(unittest.TestCase):
    def setUp(self):
        self.t = tc.TestChain("test_generated_int_stops_at_green_with_no_authority_then_the_orchestrator_key_pushes_it")
        self.t.setUp()
        self.addCleanup(self.t.doCleanups)
        self.addCleanup(self.t.tearDown)

    def step(self, prompt=KONTROL, body=GOOD, sid="SRC", done=(), lanes=None, key="prompts/SRC.md"):
        """direct() with the started prompt and the report body under test."""
        t = self.t
        s = {"id": sid, "tier": "T1", "files": ["scripts/a.py"], **t.T2_CHAIN}
        t.git.fail.setdefault(t.PIN + ("rev-list",), (0, f"{t.SHA} {t.git.main}\n"))
        t.src_prompt(s)
        p = t.base / "prompts" / f"{sid}.md"
        if prompt is None:
            p.unlink()
        else:
            p.write_bytes(prompt if isinstance(prompt, bytes) else prompt.encode("utf-8"))
        t.c.chain_pending = []
        ap = {"chain": {f"{sid}@{t.SHA}": {"steps": list(done), "at": 1}}} if done else {}
        t.report(sid, "PASS", extra=t.PICK + body)
        ln = {"status": "PASS", "base": t.git.main,
              "report": str(t.root / ".claude/worktrees/wt/build/reports" / f"{sid}.md")}
        if key is not None:
            ln["prompt"] = key
        return t.c.chain_step(s, ln, lanes or {}, ap, set()), ap

    def test_missing_id_refuses_before_the_first_review_step(self):
        why, ap = self.step(body=BAD)
        self.assertEqual(why, "checklist: missing id CK05")
        self.assertNotIn("chain_slices", ap)
        self.assertFalse((self.t.root / "build/conveyor/prompts/CLREV-SRC.md").exists())

    def test_valid_report_writes_the_review_step(self):
        why, ap = self.step()
        self.assertIsNone(why)
        self.assertIn("CLREV-SRC", [x["id"] for x in ap["chain_slices"]])

    def test_missing_self_check_refuses(self):
        why, _ = self.step(body="CHECKLIST: CK01 OK, CK05 OK\n")
        self.assertEqual(why, "checklist: missing ÖZDENETİM line")

    def test_old_prompt_is_not_checked(self):
        why, ap = self.step(prompt=OLD, body="no checklist, no self-check\n")
        self.assertIsNone(why)
        self.assertIn("CLREV-SRC", [x["id"] for x in ap["chain_slices"]])

    def test_unreadable_prompt(self):
        for prompt in (None, b"\xff\xfe\xfa bad utf-8"):
            with self.subTest(prompt=prompt):
                self.assertEqual(self.step(prompt=prompt)[0], "checklist: prompt unreadable")

    def test_no_or_non_str_prompt_path_is_not_checked(self):
        for key in (None, 5):
            with self.subTest(key=key):
                why, ap = self.step(prompt=None, body=BAD, key=key)
                self.assertIsNone(why)
                self.assertIn("chain_slices", ap)

    def test_review_int_and_afx_sources_are_never_checked(self):
        for sid in ("CLREV-SRC", "CDX-SRC", "INT-SRC", "SRC-AFX"):
            with self.subTest(sid=sid):
                why, _ = self.step(body=BAD, sid=sid)
                self.assertEqual(why, "an INT, CLREV, CDX or AFX lane is never chained")

    def test_orch_source_is_not_checked(self):
        why, _ = self.step(body=BAD, sid="ORCH-X")
        self.assertFalse(str(why).startswith("checklist:"), why)

    def test_later_steps_are_not_rechecked(self):
        lanes = {"CLREV-SRC": self.t.step_ln("CLREV-SRC")}
        why, _ = self.step(body=BAD, done=("CLREV-SRC",), lanes=lanes)
        self.assertFalse(str(why).startswith("checklist:"), why)

    def test_report_cap_is_the_chain_report_cap(self):
        self.assertEqual(conveyor.REPORT_PIN_MAX, checklist.MAX_REPORT)

    def test_hostile_report_text_refuses_without_raising(self):
        def check(v):
            try:
                v.encode("utf-8")
            except UnicodeEncodeError:
                return  # a lone surrogate cannot be written as a report file
            why, ap = self.step(body=v + "\n")
            self.assertTrue(why.startswith("checklist: "), why)
            self.assertNotIn("\n", why)
            self.assertNotIn("chain_slices", ap)
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)

    def test_race_prompt_rewritten_while_the_chain_reads_it(self):
        t, stop, errors = self.t, threading.Event(), []
        p = t.base / "prompts" / "SRC.md"

        def writer():
            n = 0
            while not stop.is_set():
                try:
                    p.write_text((KONTROL, OLD)[n % 2], encoding="utf-8")
                except OSError:
                    pass  # the reader holds it open: try again
                n += 1

        self.step(body=BAD)
        th = threading.Thread(target=writer)
        th.start()
        try:
            for _ in range(200):
                try:
                    t.c.chain_pending = []
                    ln = {"status": "PASS", "base": t.git.main, "prompt": "prompts/SRC.md",
                          "report": str(t.root / ".claude/worktrees/wt/build/reports/SRC.md")}
                    why = t.c.chain_step({"id": "SRC", "tier": "T1", "files": ["scripts/a.py"], **t.T2_CHAIN},
                                         ln, {}, {}, set())
                except Exception as e:  # noqa: BLE001 - the contract is that it never raises
                    errors.append(repr(e))
                    continue
                self.assertTrue(why is None or isinstance(why, str) and "\n" not in why, why)
        finally:
            stop.set()
            th.join()
        self.assertEqual(errors, [])


class TestRealTriggersCK13(unittest.TestCase):
    """KONTROLLISTE5: the real triggers file puts CK13 in the KONTROL block of a service-host change only."""
    ROOT = Path(__file__).resolve().parents[1]

    def ids(self, files):
        refused = []
        text = checklist.inject(self.ROOT, "TASK\n\n", files, refused.append)
        self.assertEqual(refused, [])
        return [ln.split(":", 1)[0] for ln in text.splitlines() if ln[:2] == "CK"]

    def test_service_host_change_gets_ck13(self):  # acceptance 1
        for f in ("jarvis/face/service_host.py", "jarvis\\face\\local_service.py"):
            with self.subTest(f=f):
                self.assertIn("CK13", self.ids([f, "tests/test_face_net_server.py"]))
        self.assertIn("CK13: A component a window sees", checklist.inject(self.ROOT, "", ["jarvis/face/service_host.py"], None))

    def test_tests_only_change_has_no_ck13(self):  # acceptance 1 negative
        for files in (["tests/test_face_net_server.py"], ["tests/test_face_host_parity.py", "tests/test_checklist.py"]):
            with self.subTest(files=files):
                got = self.ids(files)
                self.assertNotIn("CK13", got)
                self.assertIn("CK05", got)  # the block itself is still injected
        adversarial.each(self, ["jarvis/face/service_host.pyc", "jarvis/face/other/service_host.py", None, 1],
                         lambda f: self.assertNotIn("CK13", self.ids([f])))


if __name__ == "__main__":
    unittest.main()
