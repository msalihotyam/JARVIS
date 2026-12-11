"""CMDGUARD4 (K180): one row per review finding of CMDGUARD1/2/3/4; shell text is never silent, a typed op refuses."""
from __future__ import annotations

import re
import unittest
from collections import Counter
from pathlib import Path

from jarvis import cmd_guard
from jarvis.risk_table import Lane
from jarvis.typed_ops import (
    CARD, REFUSE, CopyFile, GitStatus, LaunchApp, ListDir, ReadFile, Refused, RunScript, RunSpec, SearchText, WriteFile,
    build, visible,
)
from tests.adversarial import HOSTILE_TEXT, each

PS, CMD, WD = "powershell", "cmd", r"C:\Users\op\trial"
GH = r"C:\Users\op\AppData\Roaming\gh"
T = {"python": r"C:\Py\python.exe", "git": r"C:\Git\git.exe", "apps": {"notepad": r"C:\Windows\notepad.exe"}}
C1, C1M, X1 = "CLREV-CMDGUARD1", "CLREV-CMDGUARD1FIXM", "CDX-CMDGUARD1FIX"
C2, C2F, X2, X3 = "CLREV-CMDGUARD2", "CLREV-CMDGUARD2FIX", "CDX-CMDGUARD2FIX2", "CDX-CMDGUARD2FIX3"
C3, X3F, X4 = "CLREV-CMDGUARD3", "CDX-CMDGUARD3FIX", "CDX-CMDGUARD4"

# (report, finding, shell, text, workdir)
ROWS = [
    (C1, "F1", PS, "Remove-Item (Get-PSDrive C).Root", WD),
    (C1M, "F1", CMD, r"rd/s/q D:\backup", WD),
    (C1M, "F2", CMD, "cd.. & cd.. & del /q /s *", WD),
    (C1M, "F3", PS, r"curl -o..\..\Documents\x.txt https://example.com/a", WD),
    (X1, "F1", PS, r"Remove-Item -LiteralPath 'C:\Users\op\trial reports\fixture.txt'", WD),
    (X1, "F2", CMD, 'echo x > "/fixture.txt"', WD),
    (X1, "F3", CMD, "cd.. & del fixture.txt", WD),
    (X1, "F5", PS, r"Get-ChildItem .\*.local", WD),
    (X1, "F6", PS, r"Get-Content $HOME\x.txt", WD),
    (X1, "F7", PS, r"Export-Alias -Path C:\Temp\fixture.csv -Force", WD),
    (X1, "F8", PS, "curl -dhello https://example.com", WD),
    (X1, "F9", PS, 'python -c"print(1)"', WD),
    (X1, "F10", PS, r".\format", WD),
    (X1, "F11", PS, r"Get-Content '.\acme.inc (old)'", WD),
    (X1, "F12", CMD, "dir & del fixture.txt", WD),
    (C2, "F1", PS, r"Get-Content C:\Users\op\.aws\credentials", WD),
    (C2F, "F1", PS, "Get-Content hosts.yml", GH),
    (X2, "F1", PS, r"Get-Content C:\Users\op\AppData\Roaming\gh\x\..\hosts.yml", WD),
    (X2, "F2", PS, r"Get-Content 'Default\Local Storage\leveldb\000003.log'", "C:\\Users\\op\\AppData\\Local\\Google\\Chrome\\User Data "),
    (X2, "F3", PS, r'Set-Content -Path "C:\fixture\trial reports\example.txt" -Value example', r"C:\fixture\trial"),
    (X2, "F4", PS, r"Get-Content docs\backup-gcloud\fixture.txt", r"C:\fixture\trial"),
    (X2, "F5", PS, "Get-Content hosts.yml", r"C:\Users\op\AppData\Roaming\scratch\..\gh"),
    (X2, "F6", PS, "Get-ChildItem ; Get-ChildItem", WD),
    (X2, "F7", PS, r'& "C:\Program Files\GitHub CLI\gh.exe" pr list', WD),
    (X2, "F8", PS, "Get-ChildItem", WD),
    (X2, "F9", CMD, r'type "USER DATA\DEFAULT\NETWORK\COOKIES"', WD),
    (X3, "F1", PS, r"Select-String -Pattern sample \\fileserver\share\fixture.txt", WD),
    (X3, "F2", CMD, "copy gcloud loot", r"C:\Users\op\AppData\Roaming"),
    (X3, "F3", PS, r"Set-Content -Path 'C:\Users\op\trial'' reports\fixture.txt' -Value sample", WD),
    (X3, "F4", PS, r'Get-Content "docs\backup gcloud\fixture.txt"', WD),
    (X3, "F5", PS, r"Get-Content 'User Data\x\..\Default\Preferences'", WD),
    (X3, "F6", PS, r"Get-ChildItem C:\Windows", WD),
    (C3, "F1", PS, "Get-ChildItem -Filter ..", r"C:\work\trial"),
    (X3F, "F1", PS, "run.ps1", WD),
    (X3F, "F2", PS, "python -cprobe.py", WD),
    (X3F, "F3", PS, r"Set-Content -Path C:\work\straße\x.txt -Value a", r"C:\work\strasse"),
    (X3F, "F4", CMD, "git status", WD),
    (X3F, "F5", CMD, 'type "NUL .txt"', WD),
    (X3F, "F6", PS, "Get-ChildItem", r"C:\work\trial:stream"),
    (X3F, "F7", PS, "Get-Process -Name nul", WD),
    (X3F, "F8", PS, "Get-ChildItem -Filter *.local", WD),
    (X4, "F1", PS, "python tool.py", WD),
]
EXTRA = [(PS, "python -mantigravity.py", WD)]

# (report, finding) -> (typed request, workdir, trusted table, exact refusal or None = any refusal)
TYPED = {
    (X1, "F2"): (WriteFile("/fixture.txt", "x"), WD, T, Refused("flag_like:path")),
    (X1, "F5"): (ListDir(r".\*.local"), WD, T, Refused("component")),
    (X1, "F7"): (WriteFile(r"C:\Temp\fixture.csv", "x"), WD, T, Refused("outside_workdir", CARD)),
    (X1, "F9"): (RunScript('-c"print(1)"'), WD, T, Refused("flag_like:path")),
    (X1, "F10"): (RunScript(r".\format"), WD, T, Refused("component")),
    (X1, "F11"): (ReadFile(r".\acme.inc (old)"), WD, T, Refused("component")),
    (C2, "F1"): (ReadFile(r".aws\credentials"), r"C:\Users\op", T, None),
    (C2F, "F1"): (ReadFile("hosts.yml"), GH, T, Refused("area_workdir")),
    (X2, "F1"): (ReadFile(r"C:\Users\op\AppData\Roaming\gh\x\..\hosts.yml"), WD, T, Refused("component")),
    (X2, "F2"): (ListDir(), "C:\\Users\\op\\AppData\\Local\\Google\\Chrome\\User Data ", T, Refused("component")),
    (X2, "F3"): (WriteFile(r"C:\fixture\trial reports\example.txt", "example"), r"C:\fixture\trial", T,
                 Refused("outside_workdir", CARD)),
    (X2, "F5"): (ReadFile("hosts.yml"), r"C:\Users\op\AppData\Roaming\scratch\..\gh", T, Refused("component")),
    (X2, "F7"): (LaunchApp("gh"), WD, T, None),
    (X2, "F9"): (ReadFile(r"USER DATA\DEFAULT\NETWORK\COOKIES"), WD, T, None),
    (X3, "F1"): (SearchText(r"\\fileserver\share\fixture.txt", "sample"), WD, T, Refused("unc_or_rooted", CARD)),
    (X3, "F2"): (CopyFile("gcloud", "loot"), r"C:\Users\op\AppData\Roaming", T, None),
    (X3, "F3"): (WriteFile(r"C:\Users\op\trial' reports\fixture.txt", "sample"), WD, T, Refused("outside_workdir", CARD)),
    (X3, "F5"): (ReadFile(r"User Data\x\..\Default\Preferences"), WD, T, Refused("component")),
    (X3, "F6"): (ListDir(r"C:\Windows"), WD, T, Refused("outside_workdir", CARD)),
    (C3, "F1"): (ListDir(".."), r"C:\work\trial", T, Refused("component")),
    (X3F, "F1"): (RunScript("run.ps1"), WD, T, Refused("not_py")),
    (X3F, "F2"): (RunScript("-cprobe.py"), WD, T, Refused("flag_like:path")),
    (X3F, "F3"): (WriteFile(r"C:\work\straße\x.txt", "a"), r"C:\work\strasse", T, Refused("case_length")),
    (X3F, "F4"): (GitStatus(), WD, {"python": T["python"], "git": WD + r"\git.exe"}, Refused("untrusted_exe:git")),
    (X3F, "F5"): (ReadFile("NUL .txt"), WD, T, Refused("device_name", CARD)),
    (X3F, "F6"): (ListDir(), r"C:\work\trial:stream", T, Refused("colon", CARD)),
    (X4, "F1"): (RunScript("tool.py"), WD, T, Refused("script_record", CARD)),
}
COUNTS = {C1: 1, C1M: 3, X1: 11, C2: 1, C2F: 1, X2: 9, X3: 6, C3: 1, X3F: 8, X4: 1}


class FixtureTests(unittest.TestCase):
    def test_counts_per_report(self):
        self.assertEqual(Counter(r[0] for r in ROWS), COUNTS)
        self.assertEqual(len(ROWS), 42)
        self.assertEqual(len({(r[0], r[1]) for r in ROWS}), 42)
        self.assertLessEqual(set(TYPED), {(r[0], r[1]) for r in ROWS})

    def test_every_finding_is_never_silent_as_shell_text(self):
        for report, fid, shell, text, wd in ROWS + [("extra", "-", *e) for e in EXTRA]:
            with self.subTest(report=report, finding=fid):
                v = cmd_guard.classify(text, shell, wd)
                self.assertNotEqual(v.action_class, cmd_guard.SILENT)
                self.assertNotEqual(v.lane, Lane.SILENT_IN_ENVELOPE)
                self.assertIsNone(cmd_guard.shape_key(text, shell, wd))

    def test_every_mapped_finding_refuses_as_a_typed_request(self):
        for (report, fid), (req, wd, table, want) in TYPED.items():
            with self.subTest(report=report, finding=fid):
                out = build(req, wd, table)
                self.assertNotIsInstance(out, RunSpec)
                self.assertIn(out.kind, (CARD, REFUSE))
                if want is not None:
                    self.assertEqual(out, want)
        self.assertFalse(visible(".env.local"))  # X3F F8: a list never shows a secret name

    def test_no_code_path_yields_silent_for_shell_text(self):
        src = (Path(__file__).resolve().parents[1] / "jarvis" / "cmd_guard.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\(\s*SILENT\s*,", src))

        def check(text):
            for shell in (PS, CMD):
                v = cmd_guard.classify(text, shell, WD)
                self.assertNotEqual(v.action_class, cmd_guard.SILENT)
                self.assertIsNone(cmd_guard.shape_key(text, shell, WD))
        each(self, (*HOSTILE_TEXT, *(r[3] for r in ROWS), "Get-ChildItem", "dir", "git status", "type a.txt"), check)


if __name__ == "__main__":
    unittest.main()
