"""Change-triggered checklist (KONTROLLISTE1R).

dev/checklist/triggers.json maps file globs to LESSONS items. The conveyor
appends the items whose globs hit a slice's owned files to the dispatched
prompt. Pure: reads one file, no network, no model. No public function raises;
a bad file is a Refused record.
"""
import fnmatch
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePath

PATH = "dev/checklist/triggers.json"
MAX_BYTES = 64 * 1024
MAX_ITEMS = 40
MAX_TEXT = 200
KEYS = frozenset({"id", "globs", "text", "source"})
ID_RE = re.compile(r"CK[0-9]{2}")
HEADER = "KONTROL (değişikliğe göre):"
MISSING = "missing"
BOMS = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")


@dataclass(frozen=True)
class Item:
    id: str
    globs: tuple
    text: str
    source: str


@dataclass(frozen=True)
class Refused:
    reason: str


class _Bad(Exception):
    pass


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _Bad("duplicate key")
    return dict(pairs)


def _constant(name):
    raise _Bad("non-finite number")


def _clean(s):
    # "no control characters": Cc, Cf (bidi, zero-width), Cs, Co, Cn and line/paragraph separators.
    return isinstance(s, str) and bool(s) and not any(
        unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp") for ch in s)


def _glob_ok(g):
    if not _clean(g) or g[0] in "/\\" or ":" in g:
        return False
    return ".." not in re.split(r"[\\/]", g)


def _item(i, raw, seen):
    if not isinstance(raw, dict) or set(raw) != KEYS:
        raise _Bad(f"item {i}: keys must be exactly {sorted(KEYS)}")
    cid = raw["id"]
    if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
        raise _Bad(f"item {i}: id must match CK[0-9]{{2}}")
    if cid in seen:
        raise _Bad(f"item {i}: duplicate id")
    seen.add(cid)
    for key in ("text", "source"):
        v = raw[key]
        if not _clean(v) or len(v) > MAX_TEXT:
            raise _Bad(f"{cid}: {key} must be 1-{MAX_TEXT} chars without control characters")
    globs = raw["globs"]
    if not isinstance(globs, list) or not globs or not all(_glob_ok(g) for g in globs):
        raise _Bad(f"{cid}: globs must be a non-empty list of relative globs")
    return Item(cid, tuple(globs), raw["text"], raw["source"])


def load(path):
    """Items (tuple of Item) or Refused(reason); never raises. Byte-level checks first."""
    if not isinstance(path, (str, PurePath)):  # an int would be opened (and closed) as a file descriptor
        return Refused("unreadable")
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return Refused(MISSING)
    except (OSError, TypeError, ValueError):
        return Refused("unreadable")
    if len(data) > MAX_BYTES:
        return Refused(f"larger than {MAX_BYTES} bytes")
    if data.startswith(BOMS):
        return Refused("byte order mark")
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
        if not isinstance(doc, list) or len(doc) > MAX_ITEMS:
            raise _Bad(f"top level must be a list of at most {MAX_ITEMS} items")
        seen = set()
        return tuple(_item(i, raw, seen) for i, raw in enumerate(doc))
    except UnicodeDecodeError:
        return Refused("not UTF-8")
    except _Bad as e:
        return Refused(str(e))
    except (ValueError, RecursionError):
        return Refused("not valid JSON")


def _valid(i):
    return (isinstance(i, Item) and _clean(i.id) and _clean(i.text)
            and isinstance(i.globs, (list, tuple)) and all(_glob_ok(g) for g in i.globs))


def match(items, files):
    """Items whose globs hit any of files, ordered by id."""
    # shortcut: an owned entry that is itself a glob only hits by literal fnmatch; expand globs if lanes start owning them.
    if not isinstance(items, (list, tuple)) or not isinstance(files, (list, tuple)):
        return ()
    names = [f.replace("\\", "/") for f in files if isinstance(f, str)]
    hits = [i for i in items if _valid(i) and any(
        fnmatch.fnmatchcase(n, g.replace("\\", "/")) for g in i.globs for n in names)]
    return tuple(sorted(hits, key=lambda i: i.id))


def block(matched):
    """The prompt block for matched items; "" when nothing matched."""
    good = [i for i in matched if _valid(i)] if isinstance(matched, (list, tuple)) else []
    if not good:
        return ""
    return HEADER + "\n" + "\n".join(f"{i.id}: {i.text}" for i in good) + "\n" + INSTRUCTION


# KONTROLLISTE2: the lane's report answers the block; chain_step refuses the review step until it does.
INSTRUCTION = ('Report: one line "CHECKLIST: CK01 OK, CK05 NA (reason)" naming every id above (OK or NA with a reason).'
               ' Exact form: entries "CKnn OK" or "CKnn NA (reason)" joined by ", "; text after OK or NA is allowed,'
               ' and a comma starts a new entry only when an id and a space follow it.'
               ' Reviewers: verify each entry; a false OK is a finding.')
# KONTROLLISTE3: prompts dispatched before the new INSTRUCTION are still gated after a conveyor restart
_LEGACY_INSTRUCTION = ('Report: one line "CHECKLIST: CK01 OK, CK05 NA (reason)" naming every id above'
                       ' (OK or NA with a reason). Reviewers: verify each entry; a false OK is a finding.')
_INSTRUCTIONS = (INSTRUCTION, _LEGACY_INSTRUCTION)
MAX_REPORT = 1 << 20  # conveyor.REPORT_PIN_MAX, the cap on a report the chain reads
# KONTROLLISTE2RFIX2: NFKC is superlinear on one long string ("ﷺ" * 1M took 187 s), so a gated report is
# checked only when it and each "\n" line are small; real reports stay under 54k chars and 2.5k per line.
MAX_CHECKED = 128 * 1024
MAX_LINE = 4096
# KONTROLLISTE3: an entry is an id, OK or NA, then free text; strict ASCII, a fullwidth or zero-width id never matches
_ENTRY_RE = re.compile(r"(CK[0-9]{2}) (OK|NA)(?!\w)(.*)", re.S)  # "OK." and "OK (x)" pass, "OKAY" does not
_SPLIT_RE = re.compile(r", *(?=CK[0-9]{2} )")  # only a comma before an id token ends an entry
# on the folded text: a comma before an id that did not split, followed by a space, the end or an answer
# after a separator ("CK05: NA", "ck05=ok", "CK05∶NA"; Cf chars and combining marks fold away);
# KONTROLLISTE3FIX2: closing punctuation ) ] } . , ; ends a cross-reference, so "(see CK09, CK11). OK
# otherwise" passes; every other non-word char (quotes, ?, !, dashes, ∶ ∕ ·) still reads as an answer separator
_HIDDEN_ID_RE = re.compile(r",\s*CK[0-9]{2}(?=\s|$|(?:[^\w)\]}.,;]|_)*(?:OK|NA)(?!\w))", re.I)
_BLOCK_ID_RE = re.compile(r"(CK[0-9]{2}): ")
# The ÖZDENETİM block header: the word starts the line (after optional markdown markers) and ends there
# or before a non-word char, so the word inside an NA reason, in prose or with a Turkish suffix is not a header.
_SELF_RE = re.compile(r"[\s#*_>`-]*[ÖO]ZDENET[İI]M(?!\w)")
# The LANE_RULES C13 rule asks for the ÖZDENETİM block; a prompt naming either asks for it.
_C13_RE = re.compile(r"\bC13\b|ÖZDENETİM")


def _prompt_ids(prompt):
    """Ids of the injected block, read from its lines between HEADER and INSTRUCTION."""
    lines = prompt.splitlines()
    end = max((n for n, ln in enumerate(lines) if ln in _INSTRUCTIONS), default=-1)
    start = max((n for n, ln in enumerate(lines[:end]) if ln == HEADER), default=-1) if end > 0 else -1
    if start < 0:
        return None
    ids = [m[1] for ln in lines[start + 1:end] if (m := _BLOCK_ID_RE.match(ln))]
    return ids if len(ids) == end - start - 1 and len(set(ids)) == len(ids) else None


def _fold(s):
    # drops format chars and combining marks, so ", CK05́ OK" reads as ", CK05 OK"; NFKD (not NFKC) so a
    # mark that would compose with its letter ("NÁ", "Ḱ") is split off and dropped too
    return "".join(ch for ch in unicodedata.normalize("NFKD", s) if unicodedata.category(ch)[0] != "M"
                   and unicodedata.category(ch) != "Cf")


def _reason_ok(text):
    """An NA reason: free text or "(...)", 1..MAX_TEXT chars after NFKC, no control or separator chars,
    at least one letter or digit ("NA ," or "NA (-)" is no reason)."""
    r = unicodedata.normalize("NFKC", text).strip()
    if r.startswith("(") and r.endswith(")"):
        r = r[1:-1].strip()
    return _clean(r) and len(r) <= MAX_TEXT and any(ch.isalnum() for ch in r)


def _report_lines(report):
    # KONTROLLISTE4: only "\n" breaks a line, never splitlines() (U+2028, \x85, \x0b, \x1c... start no line); one "\r" per line goes
    return [ln[:-1] if ln.endswith("\r") else ln for ln in report.split("\n")]


def _checklist_problem(report, want):
    # a fullwidth or zero-width spoofed "CHECKLIST:" still counts as a line, so it cannot hide a second one;
    # KONTROLLISTE4: Cf chars fold away before the strip, so "<U+200B> CHECKLIST:" counts too
    found = [ln.strip() for ln in _report_lines(report) if _fold(ln).strip().startswith("CHECKLIST:")]
    if not found:
        return "missing CHECKLIST line"
    if len(found) > 1:
        return "two CHECKLIST lines"
    if not found[0].startswith("CHECKLIST:"):
        return "CHECKLIST line not plain ASCII"
    seen = []
    for entry in _SPLIT_RE.split(found[0][len("CHECKLIST:"):].strip()):
        m = _ENTRY_RE.fullmatch(entry.strip())
        # a spoofed or bare id after a comma did not split: refuse it rather than read it as free text
        if not m or _HIDDEN_ID_RE.search(_fold(m[3])):
            return "bad CHECKLIST entry"
        cid = m[1]
        if m[2] == "NA" and not _reason_ok(m[3]):
            return f"{cid} NA without reason"
        if cid in seen:
            return f"duplicate id {cid}"
        if cid not in want:
            return f"unknown id {cid}"
        seen.append(cid)
    missing = [i for i in want if i not in seen]
    return f"missing id {missing[0]}" if missing else None


def report_problem(report_text, prompt_text):
    """KONTROLLISTE2: why a code lane's report may not go to review, or None. Never raises.

    The CHECKLIST line is checked only when the prompt carries INSTRUCTION; the ÖZDENETİM line
    when it carries INSTRUCTION or the C13 marker. A reason is one line of at most 200 chars.
    """
    if not isinstance(prompt_text, str):
        return "prompt not text"
    if not isinstance(report_text, str):
        return "report not text"
    report, prompt = str.__str__(report_text), str.__str__(prompt_text)  # a str subclass cannot override the reads
    if len(report) > MAX_REPORT or len(prompt) > MAX_REPORT:
        return "report or prompt too large"
    gated = any(i in prompt for i in _INSTRUCTIONS)
    if not gated and not _C13_RE.search(prompt):
        return None
    lines = _report_lines(report)  # only "\n" breaks a line: not U+2028, \x1c or \r; splitlines() parts are shorter
    if len(report) > MAX_CHECKED or max(map(len, lines)) > MAX_LINE:  # before any NFKC
        return f"report over {MAX_CHECKED} chars or a line over {MAX_LINE} chars"
    if gated:
        want = _prompt_ids(prompt)
        if not want:
            return "prompt KONTROL block unreadable"
        why = _checklist_problem(report, want)
        if why:
            return why
    # per line equals the whole-report NFKC: "\n" is a starter and no char normalizes to "\n"
    if not any(_self_header(unicodedata.normalize("NFKC", ln)) for ln in lines):
        return "missing ÖZDENETİM line"
    return None


def _self_header(ln):
    # (?!\w) lets a zero-width (Cf) or combining (M*) char glue a suffix onto the word; refuse those too
    m = _SELF_RE.match(ln)
    return bool(m) and (m.end() == len(ln) or not re.match(r"Cf|M", unicodedata.category(ln[m.end()])))


def inject(root, text, files, refused):
    """text plus the block for files; text unchanged when nothing hits.

    A missing triggers file is silent; a present but refused one calls refused(reason) once.
    """
    if not isinstance(text, str) or not isinstance(root, (str, PurePath)):
        return text
    if HEADER in text:  # already carries a block: an INT -R/-S re-run is built from its parent's started prompt
        return text
    items = load(Path(root) / PATH)
    if isinstance(items, Refused):
        if items.reason != MISSING and callable(refused):
            try:
                refused(items.reason)
            except Exception:  # the callback is the caller's; inject still never raises
                pass
        return text
    b = block(match(items, files))
    return text.rstrip("\n") + "\n\n" + b + "\n" if b else text
