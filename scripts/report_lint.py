"""REPORTLINT1: print each refusal the conveyor's chain checks would give a lane report.

python scripts/report_lint.py <lane-id>  ->  exit 0 would pass, 1 would be refused, 2 report missing.
The rules are the conveyor's own functions, imported, never copied. Read-only.
"""
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import checklist  # noqa: E402
import conveyor  # noqa: E402

ROOT = conveyor.ROOT
CAP = 256 * 1024  # bytes; a report another process wrote is an outer boundary
ID_RE = re.compile(r"[A-Z0-9][A-Z0-9_-]{1,99}")  # bounded: a longer name is no file the OS can hold (EINVAL, not missing)
COMMIT_WHY = 'report needs exactly one "COMMIT: <40 hex>" line'  # chain_step's literal reason


@dataclass(frozen=True)
class Refused:
    reason: str


def read_capped(path):
    """Text of a regular file under CAP bytes, strict utf-8; Refused otherwise, None if it is missing."""
    try:
        st = os.stat(path, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        return Refused(f"unreadable: {type(e).__name__}")
    if not stat.S_ISREG(st.st_mode):
        return Refused("not a regular file")
    try:
        with open(path, "rb") as f:
            data = f.read(CAP + 1)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        return Refused(f"unreadable: {type(e).__name__}")
    if len(data) > CAP:
        return Refused(f"over {CAP} bytes")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Refused("not valid utf-8")


def lint(lane_id, root=None):
    """(exit code, reasons): 0 and [] when the conveyor would accept the report."""
    if not isinstance(lane_id, str) or not ID_RE.fullmatch(lane_id):
        return 2, [f"bad lane id (must match ^{ID_RE.pattern}$)"]
    base = Path(ROOT if root is None else root) / "build"
    text = read_capped(base / "reports" / f"{lane_id}.md")
    if text is None:
        return 2, [f"report missing: build/reports/{lane_id}.md"]
    if isinstance(text, Refused):
        return 1, [f"report {text.reason}"]
    why = []
    sha = conveyor.chain_commit(text)
    if not sha:
        why.append(COMMIT_WHY)
    review = lane_id.startswith(("CLREV", "CDX"))
    if not review and not lane_id.startswith("ORCH-"):
        prompt = read_capped(base / "conveyor" / "prompts" / f"{lane_id}.md")
        # the conveyor says this when the lane's recorded prompt cannot be read
        p = checklist.report_problem(text, prompt) if isinstance(prompt, str) else "prompt unreadable"
        if p:
            why.append(f"checklist: {p}")
    if review:
        d = lane_id
        # shortcut: no lane record here, so a T1/T2 MINOR/NIT-only report is refused too; read the tier if that bites
        if not conveyor.chain_review_pass(text) or not sha or conveyor.chain_labelled(text, "COMMIT:") != [f"COMMIT: {sha}"]:
            why.append(f"{d} did not PASS naming {(sha or '')[:7]}")
        if conveyor.chain_findings(text):
            why.append(f"{d} report has a finding line")
        elif conveyor.chain_labelled(text, "FINDINGS:") != ["FINDINGS: none"]:
            why.append(f'{d} report needs exactly one "FINDINGS: none" line')
        if d.startswith("CDX-") and not conveyor.chain_codex_ran(text):
            why.append(f"{d} report does not prove Codex ran")
    return (1 if why else 0), why


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python scripts/report_lint.py <lane-id>")
        return 2
    code, why = lint(args[0])
    enc = getattr(sys.stdout, "encoding", None) or "utf-8"
    for w in why:
        print(w.encode(enc, "backslashreplace").decode(enc))
    return code


if __name__ == "__main__":
    sys.exit(main())
