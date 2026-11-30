"""KONVATOMIC2: every chain template that writes a report writes it once, by one move at the end.

A reader (the conveyor) must never see an interim verdict, so each report-writing template
carries BLOCK verbatim and names its own report path only in the one DEFINITION.
"""

import importlib.util
import re
import shutil
import tempfile
import unittest
from pathlib import Path

from tests import adversarial

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "scripts" / "chain_templates"
_SPEC = importlib.util.spec_from_file_location("conveyor", ROOT / "scripts" / "conveyor.py")
conveyor = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(conveyor)

BLOCK = ('REPORT WRITE: write the whole report to "<report>.part" first; do not create, open or write "<report>" itself '
         'before the end; as the very last command of the run, move "<report>.part" onto "<report>" in one step '
         '(Move-Item -Force on PowerShell, mv -f on bash); after that move, never touch the report again; '
         'if the run must stop early, finish "<report>.part" with the blocked verdict and still make that one move.')
DEFINITION = "<report> = build/reports/{ID}.md"
SAMPLE = {"SRC": "N6-04", "ID": "CDX-N6-04", "SHA": "a" * 40, "MAIN": "b" * 40, "TIER": "T2",
          "BRANCH": "cdx-n6-04", "FILES": "jarvis/x.py, tests/test_x.py"}


def report_templates(folder):
    """Every template in folder that names a build/reports path (discovered, never listed by hand)."""
    return sorted(p for p in Path(folder).glob("*.md") if "build/reports/" in p.read_text(encoding="utf-8"))


def problems(text):
    """What is wrong with a report-writing template; [] when it writes its report by one final move."""
    if not isinstance(text, str):
        return ["not text"]
    out = []
    lines = text.splitlines()
    if lines.count(BLOCK) != 1:
        out.append(f"fixed block present {lines.count(BLOCK)} times, want exactly 1")
    rest = "\n".join(ln for ln in lines if ln != BLOCK)
    if rest.count(DEFINITION) != 1:
        out.append(f"report defined {rest.count(DEFINITION)} times, want exactly 1")
    rest = rest.replace(DEFINITION, "", 1)
    for direct in ("<report>", "build/reports/{ID}.md"):
        if direct in rest:
            out.append(f"another line names the report directly: {direct}")
    try:
        rendered = conveyor.fill(text, **SAMPLE)
    except Exception as exc:  # noqa: BLE001 - a fill failure is a finding, never a crash
        return out + [f"fill raised {type(exc).__name__}"]
    if re.search(r"\{[A-Z_]+\}", rendered):
        out.append("a placeholder is left after fill")
    if BLOCK not in rendered.splitlines():
        out.append("fixed block lost after fill")
    return out


class TemplateBlockTests(unittest.TestCase):
    def test_every_report_template_carries_the_block(self):
        found = report_templates(TEMPLATES)
        self.assertLessEqual({"CDX", "CLREV", "INT"}, {p.stem for p in found})
        for p in found:
            with self.subTest(template=p.name):
                self.assertEqual(problems(p.read_text(encoding="utf-8")), [])

    def test_status_stays_the_first_line_of_the_report(self):
        for name, want in (("CDX", "The first line of the file is exactly STATUS: PASS or STATUS: BLOCKED"),
                           ("CLREV", "The first line of the file is exactly STATUS: PASS or STATUS: BLOCKED"),
                           ("INT", "Report <report> = build/reports/{ID}.md: STATUS: CI_PENDING (or BLOCKED);")):
            with self.subTest(template=name):
                self.assertIn(want, (TEMPLATES / f"{name}.md").read_text(encoding="utf-8"))
        self.assertNotIn("STATUS", BLOCK)

    def test_checker_never_raises(self):
        adversarial.each(self, adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS + (b"x", ["x"]),
                         lambda v: self.assertIsInstance(problems(v), list))


class CheckerNegativeTests(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.text = (TEMPLATES / "CDX.md").read_text(encoding="utf-8")

    def broken(self, text):
        (self.dir / "CDX.md").write_text(text, encoding="utf-8")
        self.assertEqual([p.name for p in report_templates(self.dir)], ["CDX.md"])
        return problems((self.dir / "CDX.md").read_text(encoding="utf-8"))

    def test_copy_passes(self):
        self.assertEqual(self.broken(self.text), [])

    def test_block_removed_fails(self):
        self.assertTrue(self.broken(self.text.replace(BLOCK + "\n", "")))

    def test_one_word_changed_fails(self):
        self.assertTrue(self.broken(self.text.replace(BLOCK, BLOCK.replace("very last", "very final"))))

    def test_earlier_direct_write_line_fails(self):
        lines = self.text.splitlines(keepends=True)
        for extra in ("write the report to <report>\n", "write the report to build/reports/{ID}.md\n"):
            with self.subTest(extra=extra):
                self.assertTrue(self.broken("".join(lines[:2] + [extra] + lines[2:])))

    def test_new_report_template_without_block_is_discovered_and_fails(self):
        (self.dir / "NEW.md").write_text("@jarvis lane={ID}\nOUTPUT: build/reports/{ID}.md.\n", encoding="utf-8")
        (self.dir / "NOREP.md").write_text("@jarvis lane={ID}\nNo report here.\n", encoding="utf-8")
        found = report_templates(self.dir)
        self.assertEqual([p.name for p in found], ["NEW.md"])
        self.assertTrue(problems(found[0].read_text(encoding="utf-8")))

    def test_left_placeholder_fails(self):
        self.assertIn("a placeholder is left after fill", self.broken(self.text + "{UNKNOWN}\n"))


if __name__ == "__main__":
    unittest.main()
