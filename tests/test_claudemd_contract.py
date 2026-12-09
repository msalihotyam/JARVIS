"""Doc contract for CLAUDE.md and JARVIS_RUNBOOK.md (DETOX-CLAUDEMD2B AC1-AC6).

Read-only: opens only the two files at the repo root, never data/, ~/.jarvis or .env*.
"""

import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLAUDE_MD = ROOT / "CLAUDE.md"
RUNBOOK_MD = ROOT / "JARVIS_RUNBOOK.md"
MAX_CHARS = 4200

# AC3: every hard rule of CLAUDE.md at review base 2e24652, pinned by stable anchors.
# (name, anchors that must share one bullet of "## Sert kurallar", reason after "Neden:" or None)
HARD_RULES = [
    ("uv.lock", ["`uv.lock`", "stage/commit etme"], "izlenmez"),
    ("dev/dashboard", ["`dev/dashboard/*` stage edilmez"], "dashboard emekli"),
    ("explicit-path stage", ["Stage'i yalnız açık yollarla"], "yanlışlıkla commit"),
    ("push authority + two-key gate",
     ["Açık yetki olmadan push yapma", "bir sonraki push'a taşınmaz", "`ci/*`", "iki anahtarlı kapı"],
     "Salih'in kararıdır"),
    ("queue commits to worktree branch", ["commit yalnız lane'in worktree dalına"],
     "entegrasyonu orkestratör yapar"),
    ("no reset/restore/clean/stash", ["reset / restore / clean / stash", "silmeden önce"], "geri alınamaz"),
    ("no live calls", ["Canlı connector / model / auth / ağ çağrısı", "paketli uygulamayı"],
     "maliyet ve yan etki"),
    ("protected paths", ["Korunan yollar", "`data\\**`", "`~\\.jarvis\\`", "`.env*`"],
     "operatör verisi ve sırlar"),
    ("tests never open data/jarvis.db", ["`data\\jarvis.db`'yi (canlı DB) açmaz"], "izole TEMP"),
    ("SCHEMA_VERSION 10", ["`SCHEMA_VERSION` 10'da kalır", "ALTER yok"], "rollback eski şemayı"),
    ("python -m unittest not uv run", ["`python -m unittest`", "`uv run` ile değil"], "sistem Python'unda"),
    ("green means stop", ["Green means stop: gerekli test yeşilse commit et ve dur"], "kapsamı şişirir"),
    ("full suite once", ["tam suite", "dondurulmuş ağaçta bir kez"], "suite pahalıdır"),
    ("Kural D", ["Kural D", "yük-duyarlı", "tek başına"], "makine boş değildir"),
    ("fail-closed", ["Fail-closed", "dur ve raporla"], "sessiz genişleme"),
    # the base rule had no "Neden:"; its closing clause is pinned instead
    ("git diff --check + AMENDED line",
     ["`git diff --check`", "ikinci satırında `AMENDED: <neden>`", "ilk satır her zaman STATUS"], None),
    ("native worktree + base sha", ["kendi worktree'sinde", "`git log -1` = istemdeki base SHA",
                                    "uyuşmazlıkta dur"], "sessiz çakışma"),
    ("no delete before integration", ["Entegre edilmeden worktree silinmez"], "\"entegre et\""),
    ("owned files only", ["yalnız sahip olduğu dosyalara"], "tek lane'indir"),
    ("report to build/reports", ["`build/reports/<slice-id>.md`"], "raporu depodan okur"),
]

# Lifecycle clauses AC2 lets move to the runbook "Interactive sessions" subsection.
MOVED_TO_RUNBOOK = [
    "own native worktree (`EnterWorktree name=<slice-id>`)",
    "do not run git against the canonical checkout",
    "`ExitWorktree` KEEP",
    "not removed before it is integrated",
]


def _norm(text):
    return " ".join(text.split())


def _read(path):
    # universal newlines: a CRLF checkout counts the same as LF
    return path.read_text(encoding="utf-8")


def _section(text, heading):
    """Body of a markdown heading line, up to the next heading of the same or higher level."""
    level = heading.split(" ", 1)[0]
    lines = text.splitlines()
    start = lines.index(heading)
    out = []
    for line in lines[start + 1:]:
        if line.startswith("#") and len(line.split(" ", 1)[0]) <= len(level):
            break
        out.append(line)
    return "\n".join(out)


def _blocks(text):
    """Bullets ("- " + indented continuation) and plain paragraphs, whitespace-normalised."""
    blocks, cur = [], []
    for line in text.splitlines():
        if not line.strip() or line.startswith("- ") or not line.startswith(" ") and cur and cur[0].startswith("- "):
            if cur:
                blocks.append(_norm(" ".join(cur)))
            cur = [line] if line.strip() else []
        else:
            cur.append(line)
    if cur:
        blocks.append(_norm(" ".join(cur)))
    return blocks


def _bullets(text):
    return [b for b in _blocks(text) if b.startswith("- ")]


class ClaudeMdContractTests(unittest.TestCase):
    def setUp(self):
        self.claude = _read(CLAUDE_MD)
        self.runbook = _read(RUNBOOK_MD)

    def test_ac1_claude_md_at_most_4200_chars(self):
        self.assertLessEqual(len(self.claude), MAX_CHARS)

    def test_ac2_interactive_lines_scoped_or_moved_with_pointer(self):
        start = _blocks(_section(self.claude, "## Başlarken"))
        boot = [b for b in start if "Session bootstrap" in b]
        self.assertEqual(len(boot), 1, boot)
        for anchor in ("Etkileşimli oturumlarda", "kod erişimi", "`jarvis-slice`", "`jarvis-queue`"):
            self.assertIn(anchor, boot[0])
        self.assertTrue(boot[0].startswith("Etkileşimli oturumlarda"), boot[0][:80])
        self.assertNotIn("Serena", self.claude)
        self.assertNotIn("Kod Erişimi", self.claude)
        hard = _blocks(_section(self.claude, "## Sert kurallar"))
        for header in ("Test ve bitiş", "Lane ve worktree"):
            line = [b for b in hard if b.startswith(header)]
            self.assertEqual(len(line), 1, header)
            self.assertIn("etkileşimli oturumlarda", line[0])
            self.assertIn("LANE_RULES", line[0])
        interactive = _norm(_section(self.runbook, "### Interactive sessions (moved from CLAUDE.md, DETOX-CLAUDEMD2)"))
        for anchor in ("Code access:", "Serena symbolic access first", "The source code is always the final authority"):
            self.assertIn(anchor, interactive)

    def test_ac3_every_hard_rule_kept_with_reason(self):
        bullets = _bullets(_section(self.claude, "## Sert kurallar"))
        for name, anchors, reason in HARD_RULES:
            with self.subTest(rule=name):
                hits = [b for b in bullets if all(a in b for a in anchors)]
                self.assertEqual(len(hits), 1, name)
                if reason is not None:
                    self.assertIn("Neden:", hits[0])
                    self.assertGreater(hits[0].find(reason), hits[0].index("Neden:"), name)

    def test_ac3_moved_lifecycle_rules_in_runbook_with_pointer(self):
        hard = _blocks(_section(self.claude, "## Sert kurallar"))
        header = [b for b in hard if b.startswith("Lane ve worktree")]
        self.assertEqual(len(header), 1)
        self.assertIn("runbook → \"Session bootstrap\"", header[0])
        interactive = _norm(_section(self.runbook, "### Interactive sessions (moved from CLAUDE.md, DETOX-CLAUDEMD2)"))
        self.assertIn("### Interactive sessions (moved from CLAUDE.md, DETOX-CLAUDEMD2)",
                      _section(self.runbook, "## Session bootstrap").splitlines())
        for anchor in MOVED_TO_RUNBOOK:
            with self.subTest(anchor=anchor):
                self.assertIn(anchor, interactive)

    def test_ac4_no_all_caps_words_and_reasons_kept(self):
        self.assertIsNone(re.search(r"\b(BİR|BIR|İKİNCİ|IKINCI|DUR|TIER|GREEN MEANS STOP)\b", self.claude))
        flat = _norm(self.claude)
        for lower in ("ağaçta bir kez", "ikinci satırında", "uyuşmazlıkta dur", "Green means stop"):
            self.assertIn(lower, flat)

    def test_ac5_one_b11_line_on_test_ps1_vs_test_parallel(self):
        both = [b for b in _bullets(self.claude) if "`scripts/test.ps1`" in b and "`scripts/test_parallel.py`" in b]
        self.assertEqual(len(both), 1)
        self.assertIn("etkileşimli oturumda `scripts/test.ps1`, lane'de `scripts/test_parallel.py`", both[0])

    def test_ac6_runbook_bootstrap_names_lane_class_file_not_lane_brief(self):
        boot = [b for b in _bullets(self.runbook) if b.startswith("- **Bootstrap**")]
        self.assertEqual(len(boot), 1)
        self.assertIn("`build/conveyor/notes/lanes/<class>.md`", boot[0])
        self.assertNotIn("LANE_BRIEF", boot[0])
        self.assertNotIn("LANE_BRIEF", _section(self.runbook, "## Session bootstrap"))


if __name__ == "__main__":
    unittest.main()
