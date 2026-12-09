"""REPORTLINT1: scripts/report_lint.py prints the conveyor's own chain refusals for a lane report."""
import builtins
import importlib.util
import io
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from tests import adversarial
from tests import test_conveyor_checklist2 as cl2  # module only: its classes are not collected twice

REPO = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location("report_lint", REPO / "scripts" / "report_lint.py")
rl = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(rl)
CONVEYOR_SRC = (REPO / "scripts" / "conveyor.py").read_text(encoding="utf-8")

SHA = "c" * 40
PROMPT = cl2.KONTROL
GOOD = f"STATUS: PASS\nCOMMIT: {SHA}\n" + cl2.GOOD
REV = f"STATUS: PASS\nCOMMIT: {SHA}\nFINDINGS: none\n"
CDX = REV + "CODEX RUN: rc=0 calls=1\n"


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.root = Path(td.name)
        (self.root / "build" / "reports").mkdir(parents=True)
        (self.root / "build" / "conveyor" / "prompts").mkdir(parents=True)

    def put(self, lane, report, prompt=PROMPT):
        # surrogatepass: a lone surrogate lands on disk as the invalid bytes a hostile writer would leave
        data = report if isinstance(report, bytes) else report.encode("utf-8", "surrogatepass")
        (self.root / "build" / "reports" / f"{lane}.md").write_bytes(data)
        if prompt is not None:
            (self.root / "build" / "conveyor" / "prompts" / f"{lane}.md").write_text(prompt, encoding="utf-8")

    def lint(self, lane):
        return rl.lint(lane, root=self.root)


class TestAccepted(Base):
    def test_accepted_source_and_review_reports_exit_0_no_output(self):
        for lane, body in (("SRC", GOOD), ("CLREV-SRC", REV), ("CDX-SRC", CDX), ("ORCH-X", f"COMMIT: {SHA}\n")):
            with self.subTest(lane=lane):
                self.put(lane, body)
                self.assertEqual(self.lint(lane), (0, []))
        out = io.StringIO()
        with mock.patch.object(rl, "ROOT", self.root), redirect_stdout(out):
            self.assertEqual(rl.main(["SRC"]), 0)
        self.assertEqual(out.getvalue(), "")

    def test_old_prompt_without_kontrol_is_not_checked(self):
        self.put("SRC", f"COMMIT: {SHA}\n", prompt=cl2.OLD)
        self.assertEqual(self.lint("SRC"), (0, []))


class TestConveyorParity(Base):
    """The source-lane forms come out of the conveyor's chain_step itself, then out of report_lint."""

    def conveyor_says(self, body):
        g = cl2.TestChecklistChainGate("test_valid_report_writes_the_review_step")
        g.setUp()
        self.addCleanup(g.doCleanups)
        self.addCleanup(g.tearDown)
        why, _ = g.step(body=body)
        t = g.t
        self.put("SRC", (t.root / ".claude/worktrees/wt/build/reports/SRC.md").read_bytes(),
                 prompt=(t.base / "prompts" / "SRC.md").read_text(encoding="utf-8"))
        return why

    def test_each_source_form_matches_chain_step(self):
        for name, body in (("COMMIT hex", f"COMMIT: {SHA}\n" + cl2.GOOD),
                           ("CHECKLIST C13b", "CHECKLIST: CK01 OK; CK05 OK\nÖZDENETİM:\n"),
                           ("CHECKLIST id", cl2.BAD),
                           ("ÖZDENETİM", "CHECKLIST: CK01 OK, CK05 OK\n")):
            with self.subTest(name):
                why = self.conveyor_says(body)
                self.assertIsNotNone(why)
                self.assertEqual(self.lint("SRC"), (1, [why]))

    def test_main_prints_the_reason_and_exits_1(self):
        self.put("SRC", f"STATUS: PASS\nCOMMIT: {SHA}\nCHECKLIST: CK01 OK, CK05 OK\n")
        out = io.StringIO()
        with mock.patch.object(rl, "ROOT", self.root), redirect_stdout(out):
            self.assertEqual(rl.main(["SRC"]), 1)
        self.assertEqual(out.getvalue(), "checklist: missing ÖZDENETİM line\n")

    def test_narrow_console_never_raises(self):
        self.put("SRC", f"COMMIT: {SHA}\nCHECKLIST: CK01 OK, CK05 OK\n")
        with mock.patch.object(rl, "ROOT", self.root), adversarial.narrow_stdout() as s:
            self.assertEqual(rl.main(["SRC"]), 1)
            s.flush()
            self.assertIn(b"missing \xd6ZDENET\\u0130M line", s.buffer.getvalue())


class TestReviewForms(Base):
    """The review-lane forms are chain_step's literal reasons with d = the lane id."""

    def test_each_review_form(self):
        rows = (("CLREV-SRC", f"STATUS: PASS\nCOMMIT: {SHA}\nF1 MAJOR: x\n", "{d} report has a finding line"),
                ("CLREV-SRC", f"STATUS: PASS\nCOMMIT: {SHA}\n", '{d} report needs exactly one "FINDINGS: none" line'),
                ("CLREV-SRC", REV + "FINDINGS: none\n", '{d} report needs exactly one "FINDINGS: none" line'),
                ("CLREV-SRC", REV.replace("PASS", "BLOCKED"), "{d} did not PASS naming {sha[:7]}"),
                ("CDX-SRC", REV, "{d} report does not prove Codex ran"))
        for lane, body, tmpl in rows:
            with self.subTest(lane=lane, tmpl=tmpl):
                self.assertIn(f'return f"{tmpl}"' if '"' not in tmpl else f"return f'{tmpl}'", CONVEYOR_SRC)
                self.put(lane, body, prompt=None)
                want = tmpl.replace("{d}", lane).replace("{sha[:7]}", SHA[:7])
                self.assertEqual(self.lint(lane), (1, [want]))

    def test_missing_commit_line(self):
        self.assertIn(f"return '{rl.COMMIT_WHY}'", CONVEYOR_SRC)
        self.put("CLREV-SRC", "STATUS: PASS\nCOMMIT: abc1234\nFINDINGS: none\n", prompt=None)
        self.assertEqual(self.lint("CLREV-SRC"), (1, [rl.COMMIT_WHY, "CLREV-SRC did not PASS naming "]))


class TestInputContract(Base):
    """GIRDI SOZLESMESI: the lane id regex, the 256 KB cap and the byte-level read."""

    def test_hostile_lane_ids_exit_2_and_open_nothing(self):
        (self.root / "build" / "SECRET.md").write_text(GOOD, encoding="utf-8")  # what "../SECRET" would reach
        ids = adversarial.HOSTILE_PATH_PARTS + ("../SECRET", "..\\SECRET", "A/B", "A\\B", "X/../SECRET", "src",
                                                "A", "", " SRC", "SRC\n", "SRC.md", None, 7, b"SRC")

        reports, real_stat = (self.root / "build" / "reports").resolve(), os.stat

        def check(lane):
            seen = []
            with mock.patch("builtins.open", side_effect=AssertionError("opened")), \
                    mock.patch.object(rl.os, "stat", lambda p, **k: seen.append(p) or real_stat(p, **k)):
                code, why = self.lint(lane)
            if isinstance(lane, str) and rl.ID_RE.fullmatch(lane):  # CON, DATA, ...: a plain name, stays in reports
                self.assertTrue(all(Path(p).parent.resolve() == reports for p in seen), seen)
                self.assertIn(code, (1, 2))
                return
            self.assertEqual((code, seen), (2, []))
            self.assertTrue(why[0].startswith("bad lane id"))
        adversarial.each(self, ids, check)

    def test_missing_report_exits_2(self):
        self.assertEqual(self.lint("NOPE"), (2, ["report missing: build/reports/NOPE.md"]))
        with mock.patch.object(rl, "ROOT", self.root), redirect_stdout(io.StringIO()):
            self.assertEqual(rl.main(["NOPE"]), 2)
            self.assertEqual(rl.main([]), 2)
            self.assertEqual(rl.main(["A", "B"]), 2)

    def test_size_cap(self):
        line = f"COMMIT: {SHA}\n"
        self.put("ORCH-X", line + "x" * (rl.CAP - len(line)), prompt=None)
        self.assertEqual(self.lint("ORCH-X"), (0, []))
        self.put("ORCH-X", line + "x" * (rl.CAP - len(line) + 1), prompt=None)
        self.assertEqual(self.lint("ORCH-X"), (1, [f"report over {rl.CAP} bytes"]))
        self.assertEqual(rl.CAP, 256 * 1024)

    def test_bytes_are_validated(self):
        self.put("ORCH-X", b"\xef\xbb\xbfCOMMIT: " + SHA.encode() + b"\n", prompt=None)
        self.assertEqual(self.lint("ORCH-X"), (0, []))
        for bad in (b"COMMIT: \xff\xfe\n", b"\xed\xa0\x80\n", b"\xc0\xaf"):
            with self.subTest(bad=bad):
                self.put("ORCH-X", bad, prompt=None)
                self.assertEqual(self.lint("ORCH-X"), (1, ["report not valid utf-8"]))
        (self.root / "build" / "reports" / "DIR.md").mkdir()
        self.assertEqual(self.lint("DIR"), (1, ["report not a regular file"]))

    def test_unreadable_prompt_is_refused_like_the_conveyor(self):
        self.put("SRC", GOOD, prompt=None)
        self.assertEqual(self.lint("SRC"), (1, ["checklist: prompt unreadable"]))
        (self.root / "build" / "conveyor" / "prompts" / "SRC.md").write_bytes(b"\xff bad")
        self.assertEqual(self.lint("SRC"), (1, ["checklist: prompt unreadable"]))

    def test_hostile_report_text_never_raises(self):
        def check(t):
            self.put("SRC", f"COMMIT: {SHA}\n{t}\n" + cl2.GOOD)
            code, why = self.lint("SRC")
            self.assertIn(code, (0, 1))
            self.assertTrue(all(isinstance(w, str) for w in why))
        adversarial.each(self, adversarial.HOSTILE_TEXT, check)


class TestMissingReport(Base):
    """Acceptance "report missing -> exit 2": every way the report can be absent exits 2; unreadable is 1, never 2 or 0."""

    MISSING = (2, ["report missing: build/reports/SRC.md"])

    def test_report_missing_exits_2(self):
        self.assertEqual(self.lint("SRC"), self.MISSING)
        out = io.StringIO()
        with mock.patch.object(rl, "ROOT", self.root), redirect_stdout(out):
            self.assertEqual(rl.main(["SRC"]), 2)
        self.assertEqual(out.getvalue(), "report missing: build/reports/SRC.md\n")

    def test_reports_dir_missing_exits_2(self):
        (self.root / "build" / "reports").rmdir()
        self.assertEqual(self.lint("SRC"), self.MISSING)
        self.assertEqual(rl.lint("SRC", root=self.root / "no-such-root"), self.MISSING)

    def test_report_vanishing_between_stat_and_open_exits_2(self):
        self.put("SRC", GOOD)
        with mock.patch("builtins.open", side_effect=FileNotFoundError("gone")):
            self.assertEqual(self.lint("SRC"), self.MISSING)

    def test_prompt_alone_is_not_a_report(self):
        (self.root / "build" / "conveyor" / "prompts" / "SRC.md").write_text(PROMPT, encoding="utf-8")
        self.assertEqual(self.lint("SRC"), self.MISSING)

    def test_other_case_id_is_refused_not_looked_up(self):
        self.put("SRC", GOOD)
        for lane in ("src", "Src"):
            with self.subTest(lane=lane):
                code, why = self.lint(lane)
                self.assertEqual(code, 2)
                self.assertTrue(why[0].startswith("bad lane id"), why)

    def test_overlong_id_exits_2_not_unreadable(self):
        # F2 probe: a 300-char name made Windows answer EINVAL -> exit 1; no such report can exist
        self.assertEqual(self.lint("A" * 100), (2, ["report missing: build/reports/" + "A" * 100 + ".md"]))
        for lane in ("A" * 101, "A" * 300):
            with self.subTest(n=len(lane)):
                code, why = self.lint(lane)
                self.assertEqual(code, 2)
                self.assertTrue(why[0].startswith("bad lane id"), why)

    def test_unreadable_report_exits_1_not_2(self):
        self.put("SRC", GOOD)
        for target, exc in (("stat", PermissionError), ("open", PermissionError), ("open", ValueError)):
            with self.subTest(target=target, exc=exc.__name__):
                p = (mock.patch.object(rl.os, "stat", side_effect=exc("denied")) if target == "stat"
                     else mock.patch("builtins.open", side_effect=exc("denied")))
                with p:
                    self.assertEqual(self.lint("SRC"), (1, [f"report unreadable: {exc.__name__}"]))


class TestHygiene(Base):
    """Lane-test hygiene: no network, every open stays under the given root, protected paths never touched."""

    def test_only_the_root_is_opened_and_no_socket(self):
        seen, real_open, real_stat = [], builtins.open, os.stat

        def rec_open(p, *a, **k):
            seen.append(str(p))
            return real_open(p, *a, **k)

        def rec_stat(p, *a, **k):
            seen.append(str(p))
            return real_stat(p, *a, **k)
        self.put("SRC", GOOD)
        self.put("CDX-SRC", CDX)
        no_net = AssertionError("network")
        with mock.patch("builtins.open", rec_open), mock.patch.object(rl.os, "stat", rec_stat), \
                mock.patch.object(socket, "socket", side_effect=no_net), \
                mock.patch.object(socket, "create_connection", side_effect=no_net), \
                mock.patch.object(rl, "ROOT", self.root), redirect_stdout(io.StringIO()):
            for lane in ("SRC", "CDX-SRC", "NOPE"):
                rl.main([lane])
        self.assertTrue(seen)
        for p in seen:
            self.assertTrue(Path(p).resolve().is_relative_to(self.root.resolve()), p)
            low = p.replace("\\", "/").lower()
            for bad in ("jarvis.db", "/.jarvis", "/.env", "/data/", "/talk/"):
                self.assertNotIn(bad, low)

    def test_cli_is_read_only(self):
        def status():
            return subprocess.run(["git", "status", "--short"], cwd=REPO, capture_output=True, text=True,
                                  check=True).stdout
        before = status()
        r = subprocess.run([sys.executable, str(REPO / "scripts" / "report_lint.py"), "REPORTLINT-NO-SUCH-LANE"],
                           cwd=REPO, capture_output=True, text=True, timeout=120)
        self.assertEqual((r.returncode, r.stdout), (2, "report missing: build/reports/REPORTLINT-NO-SUCH-LANE.md\n"))
        r = subprocess.run([sys.executable, str(REPO / "scripts" / "report_lint.py"), "../x"],
                           cwd=REPO, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 2)
        self.assertEqual(status(), before)
        self.assertNotIn("def heartbeat", (REPO / "scripts" / "report_lint.py").read_text(encoding="utf-8"))
