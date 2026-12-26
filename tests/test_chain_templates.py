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

BLOCK = ('REPORT WRITE: C7 (write "<report>.part", then move it onto "<report>" once, as the last command; '
         'also when the run stops early).')
THREAT = "\n".join((
    "THREAT MODEL (ÖN FRONT_20261130-0850; severity rule for findings):",
    "- Internal API (callers are only JARVIS's own code: work_*, n6_*, conveyor helpers, pure jarvis/face modules). "
    "IN scope: wrong type, None, bool for a number, NaN / inf, huge numbers (10**400, above 2**53), str / dict subclasses, "
    "broken / missing / empty / directory files, two-process or two-thread races, symlink and path tricks, "
    "Windows-specific path forms. OUT of scope: objects whose metaclass raises; classes that deliberately break dunders "
    "(__eq__, __hash__, __name__, __len__, __iter__, __index__ ...); __new__ tricks leaving slots unset; corrupting the "
    "runtime with gc / sys.settrace / monkeypatch. An out-of-scope finding is a NIT: it opens no FIX and does not block.",
    "- External boundary (anything that takes bytes or text from outside: wire / port decoding, network requests, files "
    "written by another process or the user, brain tool server inputs, Telegram, model answers): additionally IN scope: "
    "any byte sequence, broken JSON / UTF-8, duplicate keys, depth and size attacks. Hostile Python objects cannot arise "
    "there (data arrives as bytes), so that class is out of scope there too.",
    "- Security invariants are NOT narrowed by this model: the read-only boundary, allow-lists, no leak of secret content "
    "and the ban on unauthorised live calls can always be MAJOR / BLOCKER.",
))
THREAT_TEMPLATES = ("CLREV", "CDX")
DEFINITION = "<report> = build/reports/{ID}.md"
SAMPLE = {"SRC": "N6-04", "ID": "CDX-N6-04", "SHA": "a" * 40, "MAIN": "b" * 40, "TIER": "T2",
          "BRANCH": "cdx-n6-04", "FILES": "jarvis/x.py, tests/test_x.py",
          "CODEX_MODEL": "gpt-6.2-sol", "CODEX_EFFORT": "high"}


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


def threat_problems(text):
    """[] when text carries THREAT exactly once, as consecutive lines, directly after the REPORT WRITE line."""
    if not isinstance(text, str):
        return ["not text"]
    lines, want = text.splitlines(), THREAT.split("\n")
    at = [i for i in range(len(lines) - len(want) + 1) if lines[i:i + len(want)] == want]
    if len(at) != 1:
        return [f"threat block present {len(at)} times, want exactly 1"]
    if at[0] == 0 or lines[at[0] - 1] != BLOCK:
        return ["threat block does not directly follow the REPORT WRITE line"]
    return []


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
        self.assertTrue(self.broken(self.text.replace(BLOCK, BLOCK.replace("last command", "final command"))))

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


class ThreatModelTests(unittest.TestCase):
    def test_each_chain_template_carries_threat_after_report_write(self):
        for name in THREAT_TEMPLATES:
            with self.subTest(template=name):
                text = (TEMPLATES / f"{name}.md").read_text(encoding="utf-8")
                self.assertEqual(threat_problems(text), [])
                self.assertEqual(text.count(THREAT), 1)
                self.assertIn(THREAT, conveyor.fill(text, **SAMPLE))

    def test_int_carries_no_threat_block_and_ends_with_report_write(self):
        """LANETEXT4: an integration rates no findings, so INT names no severity rule."""
        text = (TEMPLATES / "INT.md").read_text(encoding="utf-8")
        self.assertNotIn("THREAT MODEL", text)
        for line in THREAT.split("\n"):
            self.assertNotIn(line, text)
        self.assertEqual(text.splitlines()[-1], BLOCK)

    def test_block_has_no_tab_or_trailing_space(self):
        for i, line in enumerate(THREAT.split("\n")):
            with self.subTest(line=i):
                self.assertNotIn("\t", line)
                self.assertEqual(line, line.rstrip())
        self.assertEqual(len(THREAT.split("\n")), 4)

    def test_checker_never_raises(self):
        adversarial.each(self, adversarial.HOSTILE_TEXT + adversarial.HOSTILE_NUMBERS + (b"x", ["x"]),
                         lambda v: self.assertIsInstance(threat_problems(v), list))


class ThreatNegativeTests(unittest.TestCase):
    def setUp(self):
        self.text = (TEMPLATES / "CDX.md").read_text(encoding="utf-8")
        self.assertEqual(threat_problems(self.text), [])

    def test_one_character_changed_fails(self):
        positions = sorted({0, len(THREAT) - 1, THREAT.index("NIT"), THREAT.index("BLOCKER"), THREAT.index("Ö")})
        for pos in positions:
            with self.subTest(pos=pos):
                changed = THREAT[:pos] + ("x" if THREAT[pos] != "x" else "y") + THREAT[pos + 1:]
                self.assertTrue(threat_problems(self.text.replace(THREAT, changed)))

    def test_block_twice_fails(self):
        self.assertTrue(threat_problems(self.text.replace(THREAT, THREAT + "\n" + THREAT)))

    def test_block_missing_fails(self):
        self.assertTrue(threat_problems(self.text.replace(THREAT + "\n", "")))

    def test_block_not_after_report_write_fails(self):
        moved = self.text.replace(THREAT + "\n", "").replace(BLOCK + "\n", BLOCK + "\nextra line\n" + THREAT + "\n")
        self.assertIn("threat block does not directly follow the REPORT WRITE line", threat_problems(moved))
        self.assertIn("does not directly follow", threat_problems(THREAT + "\n" + BLOCK + "\n")[0])


class CdxFlagsTests(unittest.TestCase):
    """CDXFLAGS1: codex > 0.171.0 rejects -c tools.view_image=false; the read-only boundary stays."""
    BEFORE = {"shell_tool", "unified_exec", "apps", "browser_use", "browser_use_external", "computer_use",
              "plugins", "hooks", "memories"}

    def setUp(self):
        text = conveyor.fill((TEMPLATES / "CDX.md").read_text(encoding="utf-8"), **SAMPLE)
        (self.line,) = [ln for ln in text.splitlines() if "codex exec " in ln]
        self.argv = self.line.split()

    def test_view_image_is_a_disable_flag(self):
        self.assertIn("--disable view_image", self.line)
        self.assertNotIn("tools.view_image", (TEMPLATES / "CDX.md").read_text(encoding="utf-8"))

    def test_disable_set_keeps_every_old_feature_and_view_image(self):
        from jarvis.codex import CODEX_DISABLED_FEATURES
        off = {self.argv[i + 1] for i, a in enumerate(self.argv) if a == "--disable"}
        self.assertLessEqual(self.BEFORE | {"view_image"}, off)
        self.assertLessEqual(self.BEFORE | {"view_image"}, set(CODEX_DISABLED_FEATURES))

    def test_sandbox_and_isolation_flags_unchanged(self):
        for flag in ("-s read-only", "-c approval_policy=never", "--ephemeral", "--ignore-user-config",
                     "--ignore-rules", "-m gpt-6.2-sol -c model_reasoning_effort=high"):
            with self.subTest(flag=flag):
                self.assertEqual(self.line.count(f" {flag} "), 1)

    def test_cdxfeat2_disables_0_177_4_default_on_features_and_keeps_old(self):
        new = ("daemon_updates", "daemon_auto_start", "model_catalog_lookup", "pets", "pets_creation",
               "in_app_local_automation", "browser_annotation_api")
        pairs = [self.argv[i + 1] for i, a in enumerate(self.argv) if a == "--disable"]
        for name in (*new, *sorted(self.BEFORE | {"view_image"})):
            with self.subTest(feature=name):
                self.assertEqual(pairs.count(name), 1)


class CdxVerdictRuleTests(unittest.TestCase):
    """CDXSTATUS1: MINOR-only is PASS; the verdict rule and the severity floor sit once, after OUTPUT."""
    RULE = ("VERDICT RULE: STATUS follows only the verified severities and the run state. STATUS: BLOCKED only when "
            "at least one finding line is BLOCKER or MAJOR after your own verification, or when Codex did not run, "
            "hit a usage limit or exited non-zero; otherwise (no findings, or MINOR / NIT only) STATUS: PASS, with "
            "every MINOR line kept in the report.")
    SEVERITY = ("A finding that affects security, signing, or the correctness of an acceptance/KPI computation is "
                "never MINOR; it is at least MAJOR.")

    def setUp(self):
        self.text = (TEMPLATES / "CDX.md").read_text(encoding="utf-8")

    def test_rule_and_severity_once(self):
        self.assertEqual(self.text.count(self.RULE), 1)
        self.assertEqual(self.text.count(self.SEVERITY), 1)
        self.assertIn(self.RULE + " " + self.SEVERITY, conveyor.fill(self.text, **SAMPLE).splitlines())

    def test_rule_line_sits_between_output_and_report_write(self):
        lines = self.text.splitlines()
        at = lines.index(self.RULE + " " + self.SEVERITY)
        self.assertTrue(lines[at - 1].startswith("OUTPUT: <report> = build/reports/{ID}.md."))
        self.assertEqual(lines[at + 1], BLOCK)

    def test_fix_slice_rule_stays(self):
        self.assertIn("PASS = no real blocker or major; else BLOCKED + one fix slice.", self.text)


SELF_MADE = "\n".join((
    "- Self-made data (CDXSEV1; internal API whose input only JARVIS's own code or JARVIS's own files produce). "
    "This class sets only the severity, not the scope: these are MINOR, not MAJOR: deep nesting or size of JARVIS's "
    "own JSON / config / state files; slow (quadratic) regex or parsing over JARVIS's own lines; duplicate JSON keys, "
    "BOM, U+2028 / NUL / control characters, bool-vs-number (1.0 == True), str / dict subclasses and huge numbers in "
    "data only JARVIS writes; symlinks or junctions inside JARVIS's own build/ folders; two JARVIS processes that the "
    "conveyor never runs at the same time. Classify by who actually produces the content, not by who could write the "
    "file: a file the user is meant to edit, or another program writes, is External boundary; a file only JARVIS "
    "writes and reads back stays self-made although the user could edit it; lane and model reports, prompts and "
    "approvals are model answers or user input, External boundary, wherever they are stored.",
    "- Never downgraded (these stay MAJOR / BLOCKER even on self-made data): any security invariant (read-only "
    "boundary, allow-lists, signing, secret / redaction leak, unauthorised live calls, Dora data, process kill "
    "targets); the external boundary class unchanged; data loss or corruption; any wrong acceptance / KPI / money / "
    "count result, logged or silent; a crash or hang on input that occurs in normal use; a broken existing test or "
    "guard; a race the conveyor can actually produce. In doubt: MAJOR (fail closed). The VERDICT RULE (where this "
    "template has one) and the security invariants above win over this class: it never lowers a finding they make at "
    "least MAJOR.",
    "- A downgrade is visible: for each finding this class downgrades, write one line at line start in the form "
    "`CHECK: downgraded F<n> per CDXSEV1 self-made data: <why>`. Write <why> in plain ASCII without these words, in "
    "any case or plural: major, blocker, blocking, critical, high, medium, severe, serious, fatal, data loss, P0, P1, "
    "P2, nor the phrases did not run and usage limit; the conveyor scans the whole report for them and one of them stops the chain.",
))
SELF_MADE_TEMPLATES = ("CDX", "CLREV")
KEEPS_MAJOR = ("any security invariant", "read-only boundary", "allow-lists", "signing", "secret / redaction leak",
               "unauthorised live calls", "Dora data", "process kill targets", "the external boundary class unchanged",
               "data loss or corruption", "any wrong acceptance / KPI / money / count result, logged or silent",
               "a crash or hang on input that occurs in normal use", "a broken existing test or guard",
               "a race the conveyor can actually produce", "In doubt: MAJOR (fail closed).",
               "The VERDICT RULE (where this template has one) and the security invariants above win over this class")
CHECK_LINE = "`CHECK: downgraded F<n> per CDXSEV1 self-made data: <why>`"
GRAVE_WORDS = ("major", "blocker", "blocking", "critical", "high", "medium", "severe", "serious", "fatal", "data loss",
               "P0", "P1", "P2")
# REVSEV1FIX F4: sha256 of the whole template without the SELF_MADE block (newlines as \n); re-pinned by LANETEXT4 (C7 line).
BASE_PIN = {"CDX": "250045b045c87838", "CLREV": "b44a4752be5e8871"}


def never_line_mutated(text, item):
    """text with item replaced only inside the "- Never downgraded" line (REVSEV1FIX F6)."""
    lines = text.split("\n")
    (i,) = [k for k, ln in enumerate(lines) if ln.startswith("- Never downgraded")]
    if item not in lines[i]:
        raise AssertionError(f"item not on the never-downgraded line: {item[:60]}")
    lines[i] = lines[i].replace(item, "x", 1)
    return "\n".join(lines)


# CODEXQUOTA1FIX3: the one later change of the CDX template, old sentence -> new text; the pin above stays valid.
LIMIT_OLD = ("If Codex reports a usage limit, does not run or exits non-zero: STATUS: BLOCKED at once with the reset time "
             "or the exit code.")
LIMIT_FORM = "STATUS: BLOCKED; the LABEL line; COMMIT: {SHA}; CODEX STOP: usage_limit; FINDINGS: none"
LIMIT_NEW = ("If Codex does not run or exits non-zero for any reason but its usage limit: STATUS: BLOCKED at once with the "
             "exit code. If Codex reports its usage limit: stop at once and read the output of every call of this round. "
             "If any call returned a finding: verify it (step 2) and write the normal STATUS: BLOCKED report with its "
             "finding lines and the reason, never the short form, which would erase them. Only when no call returned a "
             "finding: write ONLY this short form, one line each and "
             f"nothing else: {LIMIT_FORM}. The CODEX STOP line may end in the time Codex printed, copied as printed "
             "(CODEX STOP: usage_limit until Dec 27th, 2026 1:33 AM). No CHECK, RUNS, REASON, NOTE or any other line: one "
             "more line makes the report a verdict that waits for a person.")


def without_self_made(text):
    """text with the one SELF_MADE block (and its newline) removed."""
    return text.replace(SELF_MADE + "\n", "", 1)


def self_made_problems(text):
    """[] when text carries SELF_MADE once, directly after THREAT, and every never-downgrade item is in it."""
    if not isinstance(text, str):
        return ["not text"]
    out = threat_problems(text)
    lines, want = text.splitlines(), (THREAT + "\n" + SELF_MADE).split("\n")
    at = [i for i in range(len(lines) - len(want) + 1) if lines[i:i + len(want)] == want]
    if len(at) != 1:
        out.append(f"self-made block after THREAT present {len(at)} times, want exactly 1")
    keep = [ln for ln in lines if ln.startswith("- Never downgraded")]
    for item in KEEPS_MAJOR:
        if len(keep) != 1 or item not in keep[0]:
            out.append(f"never-downgrade item missing: {item[:60]}")
    return out


class SelfMadeSeverityTests(unittest.TestCase):
    """CDXSEV1: self-made-data edge cases are MINOR; security and the listed classes stay MAJOR."""

    def setUp(self):
        self.texts = {n: (TEMPLATES / f"{n}.md").read_text(encoding="utf-8") for n in SELF_MADE_TEMPLATES}

    def test_neg_security_invariants_never_downgraded_text(self):
        text = self.texts["CDX"]
        self.assertEqual(self_made_problems(text), [])
        for item in KEEPS_MAJOR:  # REVSEV1FIX F6: mutate only the Never-downgraded line, not the THREAT line
            with self.subTest(item=item):
                mutated = never_line_mutated(text, item)
                self.assertEqual(threat_problems(mutated), [])
                self.assertIn(f"never-downgrade item missing: {item[:60]}", self_made_problems(mutated))
        # the original security line of THREAT stays and is not narrowed
        self.assertTrue(self_made_problems(text.replace("ban on unauthorised live calls", "x", 1)))
        self.assertNotIn("Dora data", SELF_MADE.split("\n")[0])

    def test_neg_external_boundary_block_unchanged(self):
        external = THREAT.split("\n")[2]
        for name in SELF_MADE_TEMPLATES:
            with self.subTest(template=name):
                text = (TEMPLATES / f"{name}.md").read_text(encoding="utf-8")
                self.assertEqual(text.splitlines().count(external), 1)
                self.assertEqual(threat_problems(text), [])
        broken = self.texts["CLREV"].replace("depth and size attacks", "depth attacks", 1)
        self.assertTrue(self_made_problems(broken))
        self.assertNotIn("External boundary (", SELF_MADE)

    def test_the_quota_stop_form_of_the_template_is_the_one_the_chain_reads(self):  # CODEXQUOTA1FIX3
        text = conveyor.fill(self.texts["CDX"], **SAMPLE)
        (label,) = re.findall(r"LABEL: Codex [^\n\"`]*?tools off", text)
        form = conveyor.fill(LIMIT_FORM, **SAMPLE)
        self.assertIn(form, text)
        report = form.replace("the LABEL line", label).replace("; ", "\n") + "\n"
        self.assertTrue(conveyor.cdx_limit_only(report))
        (until,) = re.findall(r"\((CODEX STOP: [^)]+)\)", text)
        self.assertTrue(conveyor.cdx_limit_only(report.replace("CODEX STOP: usage_limit", until)))
        for more in ("CHECK: read", "RUNS: codex exec", "REASON: usage limit", "NOTE: x"):
            with self.subTest(more=more):
                self.assertFalse(conveyor.cdx_limit_only(report + more + "\n"))

    def test_neg_a_finding_of_an_earlier_call_never_ends_in_the_short_form(self):  # CODEXQUOTA1FIX4 F1
        text = conveyor.fill(self.texts["CDX"], **SAMPLE)
        head, short = text.split("write ONLY this short form", 1)
        self.assertTrue(head.endswith("Only when no call returned a finding: "))  # the condition stands on the order
        self.assertIn("If any call returned a finding: verify it (step 2) and write the normal STATUS: BLOCKED", head)
        self.assertNotIn("ONLY this short form", short)  # ordered once
        (label,) = re.findall(r"LABEL: Codex [^\n\"`]*?tools off", text)
        report = conveyor.fill(LIMIT_FORM, **SAMPLE).replace("the LABEL line", label).replace("; ", "\n") + "\n"
        self.assertTrue(conveyor.cdx_limit_only(report))
        for line in ("F1 MAJOR: a.py:3 - x", "- MAJOR: a.py:3 - x", "F1 MINOR: a.py:3 - x", "FINDINGS: 1 MAJOR",
                     "FINDINGS: F1 MAJOR a.py:3"):
            with self.subTest(line=line):  # call 1 found it, call 2 was stopped: a verdict that waits for a person
                self.assertFalse(conveyor.cdx_limit_only(report + line + "\n"))
                self.assertFalse(conveyor.cdx_limit_only(report.replace("FINDINGS: none", line)))

    def test_neg_machine_lines_unchanged(self):
        import hashlib

        def pin(text):
            base = without_self_made(text).replace(LIMIT_NEW, LIMIT_OLD, 1)
            return hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]
        for name, digest in BASE_PIN.items():  # REVSEV1FIX F4: whole template, not prefix-selected lines
            with self.subTest(template=name):
                text = self.texts[name]
                self.assertEqual(text.count(SELF_MADE + "\n"), 1)
                self.assertEqual((text.count(LIMIT_NEW), text.count(LIMIT_OLD)), (int(name == "CDX"), 0))
                self.assertEqual(pin(text), digest)
                extra = text.replace("READ-ONLY on source", "    JARVIS_NTFY_TOPIC= codex exec -s danger\nREAD-ONLY on source", 1)
                self.assertNotEqual(pin(extra), digest)
        self.assertTrue(conveyor.CHAIN_FINDING_RE.match("- HIGH confidence"))  # the guard below can fail
        for line in SELF_MADE.split("\n"):  # new lines can never read as a finding or machine line
            self.assertIsNone(conveyor.CHAIN_FINDING_RE.match(line))  # REVSEV1FIX F5
            self.assertTrue(line.startswith("- "))
            self.assertNotRegex(line, r"\{[A-Z_]+\}|<report>|build/reports/|[\x00 ]")

    def test_self_made_data_class_present_in_cdx_and_clrev(self):
        for name, text in self.texts.items():
            with self.subTest(template=name):
                self.assertEqual(self_made_problems(text), [])
                self.assertEqual(text.count(SELF_MADE), 1)
                self.assertIn(SELF_MADE, conveyor.fill(text, **SAMPLE))
        for item in ("deep nesting or size", "slow (quadratic) regex", "duplicate JSON keys", "BOM",
                     "U+2028 / NUL / control characters", "bool-vs-number (1.0 == True)", "huge numbers",
                     "symlinks or junctions inside JARVIS's own build/ folders", "these are MINOR, not MAJOR",
                     "two JARVIS processes that the conveyor never runs at the same time"):
            self.assertIn(item, SELF_MADE.split("\n")[0])

    def test_downgrade_check_line_named(self):
        for name, text in self.texts.items():
            with self.subTest(template=name):
                self.assertEqual(text.count(CHECK_LINE), 1)
                self.assertTrue(self_made_problems(text.replace(CHECK_LINE, "`CHECK: <why>`")))
        self.assertTrue(CHECK_LINE.strip("`").startswith("CHECK: "))
        self.assertNotRegex(SELF_MADE, r'"[A-Z][A-Z ]*: ')  # quoted forms are machine lines the conveyor parses


class SelfMadeReviewFixTests(unittest.TestCase):
    """REVSEV1FIX: KPI wording and precedence, provenance not writability, CHECK why free of grave words."""

    def setUp(self):
        self.texts = {n: (TEMPLATES / f"{n}.md").read_text(encoding="utf-8") for n in SELF_MADE_TEMPLATES}

    def never_line(self, text):
        (line,) = [ln for ln in text.split("\n") if ln.startswith("- Never downgraded")]
        return line

    def test_neg_wrong_kpi_never_minor_logged_or_silent(self):  # F1
        for name, text in self.texts.items():
            with self.subTest(template=name):
                line = self.never_line(text)
                self.assertNotIn("silently", line)
                self.assertIn("any wrong acceptance / KPI / money / count result, logged or silent", line)
                self.assertIn("signing", line)
                self.assertIn("win over this class: it never lowers a finding they make at least MAJOR", line)
                old = text.replace("any wrong acceptance / KPI / money / count result, logged or silent",
                                   "a silently wrong acceptance / KPI / money / count result", 1)
                self.assertTrue(self_made_problems(old))
        self.assertEqual(self.texts["CDX"].count("VERDICT RULE: STATUS follows"), 1)

    def test_neg_classify_by_provenance_not_writability(self):  # F2
        for name, text in self.texts.items():
            with self.subTest(template=name):
                self.assertNotIn("can write is External boundary, never self-made", text)
                self.assertIn("Classify by who actually produces the content, not by who could write the file", text)
                self.assertIn("a file only JARVIS writes and reads back stays self-made", text)
                self.assertNotIn("(under ~/.jarvis or build/)", text)  # a location is not provenance
                self.assertIn("lane and model reports, prompts and approvals are model answers or user input, "
                              "External boundary", text)
                self.assertIn("a file the user is meant to edit, or another program writes, is External boundary",
                              text)

    def test_neg_check_line_why_free_of_grave_words(self):  # F3
        listed = "major, blocker, blocking, critical, high, medium, severe, serious, fatal, data loss, P0, P1, P2"
        for name, text in self.texts.items():
            with self.subTest(template=name):
                self.assertEqual(text.count(listed), 1)
                self.assertIn("Write <why> in plain ASCII", text)
        self.assertEqual(listed, ", ".join(GRAVE_WORDS))
        alts = re.search(r"\((blocker[^)]*)\)", conveyor.CHAIN_GRAVE_RE.pattern).group(1).split("|")
        for alt in alts:  # every alternative the parser stops on is named in the template list
            self.assertTrue(any(re.fullmatch(alt, w, re.I) for w in GRAVE_WORDS), alt)
        self.assertIn(", nor the phrases did not run and usage limit;", self.texts["CDX"])
        for phrase in ("did not run", "usage limit"):  # chain_codex_ran refuses a CDX report naming them
            self.assertFalse(conveyor.chain_codex_ran("STATUS: PASS\nCODEX RUN: rc=0 calls=1\n"
                                                      f"CHECK: downgraded F1 per CDXSEV1 self-made data: {phrase}\n"))
        head = "STATUS: PASS\nCOMMIT: " + "a" * 40 + "\nF1 MINOR: a.py:3 own state file read twice\n"
        good = head + "CHECK: downgraded F1 per CDXSEV1 self-made data: own state file, no impact\n"
        self.assertEqual(conveyor.chain_minor_only(good), ["F1 MINOR: a.py:3 own state file read twice"])
        for word in (*GRAVE_WORDS, "Majors", "DATA-LOSS", "data_loss", "p1"):
            with self.subTest(word=word):
                self.assertRegex(word, conveyor.CHAIN_GRAVE_RE)
                bad = head + f"CHECK: downgraded F1 per CDXSEV1 self-made data: was {word} but own file\n"
                self.assertIsNone(conveyor.chain_minor_only(bad))
        self.assertIsNone(conveyor.chain_minor_only(good.replace("no impact", "kein Einfluß")))  # non-ASCII letter


if __name__ == "__main__":
    unittest.main()
