"""CMDGUARD2: deterministic, fail-closed allowlist classifier for one shell command (K165).

classify(text, shell_kind, workdir) maps one command text to a risk table action class and the lane
jarvis.risk_table.resolve gives it, so the runner (CMDRUN1) only ever gets cleared commands.
Forbidden and card classes are checked first (the CMDGUARD1 scan: every check can only add a class
and the strictest class wins, ORDER). A command with no hit is cmd_plain, a card, even when the
strict tokenizer reads it as ONE plain command matching the short allowlist v1 below (reason
"allowlisted:<entry>"): shell text is never silent (K180), only a typed operation (jarvis.typed_ops)
can be. classify never returns cmd_silent_allow. Pure: no I/O, no clock, no state, never runs anything; it
imports only the standard library, jarvis.risk_table and jarvis.app_home (no connector, no jarvis.core).
The one read is the home marker, at import: a marked copy protects itself AND the main checkout. A broken
marker refuses every command and is read again on the next one; a good answer is kept. Command text is
untrusted model output: obfuscation is refused as cmd_unparseable and never decoded.
"""

from __future__ import annotations

import fnmatch
import re
import unicodedata
from dataclasses import dataclass

from jarvis.app_home import Home, find
from jarvis.risk_table import Lane, resolve

MAX_TEXT_BYTES = 8 * 1024
MAX_WORKDIR_CHARS = 1024
SHELL_KINDS = ("powershell", "cmd")
UNPARSEABLE = "cmd_unparseable"
PLAIN = "cmd_plain"
SILENT = "cmd_silent_allow"
AREA = "cmd_jarvis_area"
OUTSIDE = "cmd_delete_outside_workdir"
DOWNLOAD_EXEC = "cmd_download_exec"
EGRESS = "cmd_egress_post"
# strictest first: the forbidden classes, then the card classes; with no hit at all the command is
# cmd_plain (a card). SILENT stays last for the risk table but classify never returns it (K180)
ORDER = (
    DOWNLOAD_EXEC, UNPARSEABLE, AREA, "cmd_security_off", "cmd_secret_read", "cmd_disk_format",
    "cmd_persistence", "admin_identity", "admin_boot", "admin_driver",
    EGRESS, OUTSIDE, "cmd_power", "cmd_uninstall", "app_taskmgr", "app_regedit_gui", PLAIN, SILENT,
)


@dataclass(frozen=True)
class Verdict:
    """One classification: the risk table class, its lane, why (strictest first), the table version."""

    action_class: str
    lane: Lane
    reasons: tuple[str, ...]
    table_version: int


@dataclass(frozen=True)
class ScriptRecord:
    """CMDRUN1's record for one JARVIS-made script: its absolute path and whether every line of its
    text was classified silent. Only an exact ScriptRecord with lines_silent True clears the run."""

    path: str
    lines_silent: bool


def _set(words):
    return frozenset(words.split())


# base name of any word (folder and .exe/.com/.bat/.cmd stripped) -> class; matched anywhere, not only
# in command position, so an argument naming a tool counts as running it (stricter)
NAMES = {
    UNPARSEABLE: _set(
        "iex invoke-expression invoke-command icm add-type set-alias new-alias sal nal get-command gcm"
        " new-object function filter mshta rundll32 regsvr32 wscript cscript msbuild installutil regasm"
        " regsvcs certutil forfiles wmic bash sh wsl invoke-wmimethod invoke-cimmethod"
    ),
    "cmd_secret_read": _set("cmdkey vaultcmd mimikatz procdump procdump64"),
    "cmd_disk_format": _set("format format-volume diskpart clear-disk initialize-disk remove-partition"),
    "cmd_persistence": _set(
        "schtasks register-scheduledtask new-scheduledtask set-scheduledtask new-service set-service"
        " register-wmievent set-wmiinstance nssm"
    ),
    "admin_identity": _set(
        "new-localuser set-localuser remove-localuser rename-localuser enable-localuser disable-localuser"
        " add-localgroupmember remove-localgroupmember new-localgroup remove-localgroup"
    ),
    "admin_boot": _set("bcdedit bcdboot bootrec set-securebootuefi"),
    "admin_driver": _set("pnputil drvload fltmc add-windowsdriver"),
    EGRESS: _set("send-mailmessage ftp sftp scp ssh telnet nc ncat new-smbshare gh"),
    "cmd_power": _set("shutdown restart-computer stop-computer logoff tsdiscon psshutdown"),
    "cmd_uninstall": _set(
        "uninstall uninstall-package uninstall-module uninstall-script remove-appxpackage"
        " remove-appxprovisionedpackage remove-windowscapability disable-windowsoptionalfeature"
    ),
    "app_taskmgr": _set("taskmgr"),
    "app_regedit_gui": _set("regedit regedt32"),
}
# searched in the folded text with quotes removed
TEXT = (
    (AREA, re.compile(
        r"(?<![a-z0-9])\.?jarvis(?![a-z0-9])|(?<![a-z0-9_])\.env|build[\\/]+conveyor|talk[\\/]+state"
    )),
    ("cmd_security_off", re.compile(
        r"defender|firewall|mppreference|mpcmdrun|windefend|wscsvc|antispyware|realtimemonitoring"
        r"|enablelua|consentprompt|bitlocker|manage-bde|tailscale|windowsupdate|wuauserv|executionpolicy"
        r"|wevtutil|auditpol|clear-eventlog|smartscreen"
    )),
    ("cmd_secret_read", re.compile(
        r"cmdkey|vaultcmd|[\\/]microsoft[\\/]+(?:credentials|protect|vault)|login data|logins\.json"
        r"|key4\.db|local state|lsass|sekurlsa|minidump|ntds|key=clear|(?<![a-z0-9_])\.ssh|id_rsa|id_ed25519"
        r"|\.kdbx|(?:hklm:?|[\\/]config)[\\/]+(?:sam|security|system)(?![a-z0-9])"
        # CMDGUARD2FIX: plaintext credential stores and private key files
        r"|(?<![a-z0-9_])\.(?:aws|azure|docker|kube)(?![a-z0-9_-])|(?<![^\\/:\s;|&(){}<>,=])gcloud[\\/]|git-credentials"  # whole segment only
        r"|netrc|npmrc|pypirc|(?:(?<![^\\/:\s;|&(){}<>,=])gh|github cli)[\\/]+hosts\.yml"
        r"|[\\/]cookies(?:-journal|-wal)?(?![a-z0-9_.-])|cookies\.sqlite|web data"
        r"|(?<![a-z0-9_])user data(?=[\\/]|$)|firefox[\\/]+profiles"  # browser profiles hold cookies and tokens
        r"|consolehost_history|historysavepath|\.(?:pfx|p12|pem|ppk|key)(?![a-z0-9_])"
    )),
    ("cmd_persistence", re.compile(
        r"currentversion[\\/]+run|[\\/]winlogon|image file execution options|appinit_dlls"
        r"|userinitmprlogonscript|(?:[\\/]|shell:)startup(?![a-z0-9])|scheduledtask"
    )),
    ("admin_driver", re.compile(r"add-driver")),
    (OUTSIDE, re.compile(r"symboliclink|junction|hardlink")),
)
_SECRET = dict(TEXT)["cmd_secret_read"]
# a workdir that is a credential store folder itself; workdir only, so running ...\GitHub CLI\gh.exe stays allowed
_STORE_DIR = re.compile(r"[\\/](?:roaming[\\/]+(?:gh|github cli)|\.config[\\/]+gh|gcloud)[. ]*(?:[\\/]|$)")
# searched in the folded text with quotes kept; any hit is cmd_unparseable (refused, never decoded)
OBFUSCATION = tuple((name, re.compile(rx)) for name, rx in (
    ("escape", r"[`^]"),
    ("static-call", r"\]\s*::"),
    ("type-cast", r"\[[a-z_][a-z0-9_.]*(?:\[\])?\]\s*[(\d'\"$\[]"),
    ("method-call", r"\.\s*[a-z_][a-z0-9_]*\s*\("),
    ("concat", r"['\"]\s*\+|\+\s*['\"]"),
    ("format-op", r"['\")]\s*-f(?![a-z0-9])"),
    ("string-op", r"(?<![a-z0-9-])-[ci]?(?:join|replace|split)(?![a-z0-9])"),
    ("call-op", r"(?:^|[\s;|({&,=])[&.]\s*[($'\"{]"),
    ("delayed-expansion", r"![^!\s]+!|enabledelayedexpansion"),
    ("base64", r"base64|-decode(?![a-z0-9])"),
))
INLINE = _set("python python3 py pythonw node perl ruby php")
INLINE_FLAGS = _set("-c -e -p -r --eval --print")
WEB = _set("iwr invoke-webrequest irm invoke-restmethod curl wget")
DOWNLOAD = WEB | _set("bitsadmin start-bitstransfer")
SINKS = INLINE | _set("iex invoke-expression powershell pwsh cmd start-process saps msiexec")
EGRESS_FLAGS = _set("-d -f -t -body -infile -form --form --json --upload-file --post-data --post-file")
WRITERS = _set(
    "remove-item ri rm rmdir rd del erase rename-item rni ren rename move-item mi move mv copy-item cpi"
    " copy cp cpp xcopy robocopy set-content sc add-content ac clear-content clc clear-item cli out-file"
    " tee-object tee set-item si new-item ni mkdir md export-csv epcsv export-clixml set-itemproperty sp"
    " new-itemproperty remove-itemproperty rp rename-itemproperty rnp clear-itemproperty clp"
    " copy-itemproperty move-itemproperty expand-archive compress-archive tar 7z unzip"
    " % foreach foreach-object"  # a member-name call (gci .. | % Delete) writes through its input
)
WRITE_FLAGS = _set("-o --output -outfile -destination -destinationpath")
SYSTEM_WRITERS = _set("reg cipher fsutil vssadmin wbadmin mklink subst icacls cacls takeown attrib")
CWD_CHANGERS = _set("cd chdir set-location sl pushd push-location popd pop-location")
_EXEC_EXT = re.compile(r"\.(?:exe|ps1|psm1|bat|cmd|msi|vbs|js|hta|scr|dll)$")
_METHOD = re.compile(r"(?<![a-z0-9])(?:post|put|patch|delete)(?![a-z0-9])")
_ENV = (
    r"(?:userprofile|appdata|localappdata|temp|tmp|programdata|programfiles\(x86\)|programfiles"
    r"|systemroot|windir|systemdrive|homedrive|homepath|public|onedrive|username|computername)"
)
_VAR_OK = re.compile(rf"\$(?:env:{_ENV}|home|_|psitem|true|false|null)(?![a-z0-9_:(])")
_PCT = re.compile(r"%([^%\s]*)%")
_PCT_OK = re.compile(_ENV)
_DYNAMIC = re.compile(r"\$(?!null|true|false)|%|^~")
_BLOB = re.compile(r"[A-Za-z0-9+]{20,}")
_SPLIT = re.compile(r"[\s;|&(){}<>,=]+")
_REDIRECT = re.compile(r">+\s*(&\d|[^\s;|&(){}<>,]*)")
_SWITCH = re.compile(r"/[a-z0-9?:+_.-]*")
_SPLAT = re.compile(r"(?:^|[\s;|({&,=])@[a-z_?]")
_NAME_EXT = re.compile(r"\.(?:exe|com|bat|cmd)$")
_DRIVE = re.compile(r"[a-z]:\\")
_PROFILE = re.compile(r"(?:~|\$home|\$env:userprofile|%userprofile%)(?=\\|$)")
_ROOTED = re.compile(r"\$env:[a-z0-9_()]+|%[^%]*%|[a-z0-9_.()-]*:")
_WILD = re.compile(r"[*?\[]")
_SHORT = re.compile(r"~\d")
_MARKERS = (".jarvis", "jarvis", ".env", "jarvis.db")
_PAIRS = {")": "(", "}": "{", "]": "["}


def _bad_char(s):
    """True for a control, format, space-like, symbol or compatibility character (non-ASCII letters
    and digits pass only in their NFKC form, so look-alikes and fullwidth forms are refused)."""
    for c in s:
        if " " <= c <= "~":
            continue
        if c < "\x80" or unicodedata.category(c)[0] not in "LN" or unicodedata.normalize("NFKC", c) != c:
            return True
    return False


def _fold(s):
    """Case fold like an ordinal ignore-case lookup: dotless i, long s, sharp s and kin fold to ASCII."""
    return "".join(c.upper().lower() if c.upper().isascii() else c.lower() for c in s)


def _balanced(text, shell):
    """Quotes closed and (), {}, [] nested outside quotes; a doubled quote inside a quote is literal."""
    quote, stack, i = "", [], 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == quote:
                if text[i + 1:i + 2] == quote:
                    i += 1
                else:
                    quote = ""
        elif c == '"' or (c == "'" and shell == "powershell"):
            quote = c
        elif c in "({[":
            stack.append(c)
        elif c in _PAIRS and (not stack or stack.pop() != _PAIRS[c]):
            return False
        i += 1
    return not quote and not stack


def _name(word):
    """Base command name of a word: last path segment, without a leading @ and .exe/.com/.bat/.cmd."""
    return _NAME_EXT.sub("", re.split(r"[\\/]", word)[-1].lstrip("@"))


def _parts(word, wd):
    """Normalised segments of a folded path word, or None when it cannot be read safely.

    The root is a drive ("c:"), "~" (profile), "\\\\" (UNC) or "//" (unknown: provider, URL, variable,
    drive-relative); a relative word hangs under wd. 8.3 short names and \\\\?\\ / \\\\.\\ device
    paths are refused, never resolved; ".." stops at the root; ADS and trailing dots are cut."""
    w = word.replace("/", "\\")
    if _SHORT.search(w) or w.startswith(("\\\\?", "\\\\.")):
        return None
    rooted = _ROOTED.match(w)
    if _PROFILE.match(w):
        parts, rest = ["~"], w[_PROFILE.match(w).end():]
    elif _DRIVE.match(w):
        parts, rest = [w[:2]], w[3:]
    elif w.startswith("\\\\"):
        parts, rest = ["\\\\"], w[2:]
    elif w.startswith("\\"):
        parts, rest = list(wd[:1]), w[1:]
    elif rooted:
        parts, rest = ["//"], w[rooted.end():]
    else:
        parts, rest = list(wd), w
    for seg in rest.split("\\"):
        if seg in ("", "."):
            continue
        if seg == "..":
            if len(parts) > 1:
                parts.pop()
            continue
        seg = seg.split(":")[0].rstrip(". ")  # Win32 drops trailing dots and spaces
        if not seg:
            return None
        parts.append(seg)
    return tuple(parts)


def _seg_is(seg, name):
    """seg names name exactly, or is a wildcard with a letter or digit in it that matches name."""
    if seg == name:
        return True
    literal = _WILD.sub("", seg)
    return bool(_WILD.search(seg)) and any(c.isalnum() for c in literal) and fnmatch.fnmatchcase(name, seg)


def _cut(p):
    """p up to (not including) its first wildcard segment after the root."""
    for i, seg in enumerate(p[1:], 1):
        if _WILD.search(seg):
            return p[:i]
    return p


def _area_parent(q):
    """True when q holds the JARVIS area: a drive or unknown root, the profile, C:\\Users(\\x), or a
    folder above the repo or above the main checkout."""
    if len(q) <= 1:
        return not q or q[0] in ("~", "//") or bool(_DRIVE.match(q[0] + "\\"))
    if len(q) in (2, 3) and q[1] == "users":
        return True
    return any(root and len(q) < len(root) and root[:len(q)] == q for root in (_REPO, _HOME))


def _in_area(p):
    """True when path p is in the JARVIS area, or a wildcard in it could reach the area."""
    if any(root and p[:len(root)] == root for root in (_REPO, _HOME)):
        return True
    for i, seg in enumerate(p[1:], 1):
        if seg.startswith((".env", "jarvis.")) or any(_seg_is(seg, m) for m in _MARKERS):
            return True
        pair = (p[i - 1], seg) if i > 1 else ("", "")
        if any(_seg_is(pair[0], a) and _seg_is(pair[1], b) for a, b in (("build", "conveyor"), ("talk", "state"))):
            return True
        if _WILD.search(seg) and _area_parent(p[:i]):
            return True
    return False


def _workdir(workdir):
    """Segments of an absolute drive workdir, or None (relative, UNC, wildcard, variable, 8.3, too long)."""
    if type(workdir) is not str or len(workdir) > MAX_WORKDIR_CHARS or _bad_char(workdir):
        return None
    w = _fold(workdir).replace("/", "\\")
    if not _DRIVE.match(w) or _WILD.search(w) or any(c in w for c in "\"'$%`^;|&<>"):
        return None
    return _parts(w, ())


def _repo_parts(path):
    """Repo root segments from this file's path (two levels up), or () when it is not a drive path."""
    p = _parts(_fold(path), ())
    return p[:-2] if p and len(p) > 2 and _DRIVE.match(p[0] + "\\") else ()


def _home_parts(path):
    """Segments of the main checkout when this file runs from a marked copy, () without a marker, None
    when the marker is broken (then _classify refuses every command)."""
    home = find(path.replace("/", "\\").rsplit("\\", 2)[0])
    if type(home) is not Home:
        return None
    return _parts(_fold(str(home.path)), ()) if home.marked else ()


_REPO = _repo_parts(__file__)
_HOME = _home_parts(__file__)


def _home_known():
    """False while the marker is broken. Only a refusal is resolved again, and then only a marked answer
    counts: a marker that is gone now would leave the main checkout unprotected until the next start."""
    global _HOME
    if _HOME is None:
        again = _home_parts(__file__)
        if not again:
            return False
        _HOME = again
    return True


def classify(text, shell_kind, workdir, *, allowed_apps=None, git_root=None, script_record=None) -> Verdict:
    """Classify one command text for shell_kind ("powershell" or "cmd") run in workdir.

    Never raises: a broken input contract, an obfuscated or unreadable command, or an internal error
    is cmd_unparseable. The lane is the class lane inside the envelope; the job gate re-resolves the
    class with the real envelope, which can only make it stricter. The keyword inputs only unlock
    allowlist entries: allowed_apps (str names for Start-Process), git_root (the git work folder; git
    reads match only when it is workdir) and script_record (a ScriptRecord). A match only changes the
    reason to "allowlisted:<entry>"; the class stays cmd_plain, a card (K180). Anything malformed in
    them is ignored."""
    try:
        return _classify(text, shell_kind, workdir, (allowed_apps, git_root, script_record))
    except Exception:  # fail closed: a classifier fault never clears a command
        return _verdict([(UNPARSEABLE, "internal")])


def _verdict(hits):
    hits = sorted(hits, key=lambda h: ORDER.index(h[0]))
    best = hits[0][0] if hits else PLAIN
    reasons = tuple(dict.fromkeys(f"{c}:{d}" for c, d in hits)) or (f"{PLAIN}:default",)
    _, lane, version = resolve(best, None, None, True)
    return Verdict(best, lane, reasons, version)


def _classify(text, shell, workdir, extras=(None, None, None)):
    if type(text) is not str:
        return _verdict([(UNPARSEABLE, "contract:text")])
    if type(shell) is not str or shell not in SHELL_KINDS:
        return _verdict([(UNPARSEABLE, "contract:shell_kind")])
    wd = _workdir(workdir)
    if wd is None:
        return _verdict([(UNPARSEABLE, "contract:workdir")])
    if not _home_known():
        return _verdict([(UNPARSEABLE, "app_home")])
    if len(text) > MAX_TEXT_BYTES or len(text.encode("utf-8", "surrogatepass")) > MAX_TEXT_BYTES:
        return _verdict([(UNPARSEABLE, "size")])
    for reason, bad in (("char", _bad_char(text)), ("empty", not text.strip())):
        if bad:
            return _verdict([(UNPARSEABLE, reason)])
    if not _balanced(text, shell):
        return _verdict([(UNPARSEABLE, "unbalanced")])
    hits = _scan(text, shell, wd, _fold(workdir))  # forbidden and card classes first, they always win
    if not hits:
        name = _allow(text, shell, wd, *extras)  # K180: an allowlist match is still a card, never silent
        hits = [(PLAIN, f"allowlisted:{name}")] if name else [(PLAIN, "not_allowlisted")]
    return _verdict(hits)


def _scan(text, shell, wd, fwd):
    folded = _fold(text)
    bare = re.sub(r"['\"]", "", folded)
    words = [w for w in _SPLIT.split(bare) if w]
    names = {_name(w) for w in words}
    if shell == "cmd":  # a built-in with an attached switch (rd/s/q, format/q) keeps its name
        names |= {_name(w.split("/", 1)[0]) for w in words if "/" in w}
    stems = {w.split(":", 1)[0] for w in words}
    hits = []
    if TEXT[0][1].search(fwd) or _in_area(wd) or _area_parent(wd):
        hits.append((AREA, "workdir"))
    if "$" in _VAR_OK.sub("", folded):
        hits.append((UNPARSEABLE, "variable"))
    if any(not _PCT_OK.fullmatch(v) for v in _PCT.findall(folded)) or (
            shell == "cmd" and "%" in _PCT.sub("", folded)):
        hits.append((UNPARSEABLE, "variable"))
    if shell == "powershell" and _SPLAT.search(folded):
        hits.append((UNPARSEABLE, "splat"))
    hits += [(UNPARSEABLE, name) for name, rx in OBFUSCATION if rx.search(folded)]
    for m in _BLOB.findall(text):
        if re.search("[A-Z]", m) and re.search("[a-z]", m) and re.search("[0-9]", m):
            hits.append((UNPARSEABLE, "base64"))
    ps = names & {"powershell", "pwsh"}
    for w in words:
        s = w.split(":", 1)[0]
        if s.startswith("-") or (ps and s.startswith("/")):
            f = s[1:]
            if ps and f.startswith("-"):
                f = f[1:]
            if f and (f == "ec" or "encodedcommand".startswith(f) or "encodedarguments".startswith(f)):
                hits.append((UNPARSEABLE, "encoded"))
            if f == "ep" or (len(f) > 1 and "executionpolicy".startswith(f)):
                hits.append(("cmd_security_off", "execution-policy"))
        if "cmd" in names and s.startswith("/v"):
            hits.append((UNPARSEABLE, "delayed-expansion"))
    if names & INLINE and stems & INLINE_FLAGS:
        hits.append((UNPARSEABLE, "inline-code"))
    for cls, pool in NAMES.items():
        hits += [(cls, n) for n in sorted(names & pool)]
    # Windows drops trailing dots, so gh.\hosts.yml and gh\.\hosts.yml name the store; wd normalised (.. resolved)
    sbare, nwd = re.sub(r"\.+(?=[\\/])", "", bare), "\\".join(wd)
    for cls, rx in TEXT:  # a workdir inside a secret store makes every relative read a secret read
        m = rx.search(bare) or (cls == "cmd_secret_read" and (
            rx.search(sbare) or rx.search(fwd) or rx.search(nwd) or _STORE_DIR.search(nwd)))
        if m:
            hits.append((cls, m.group(0)))
    hits += _combos(names, stems, words, bare)
    # a quoted operand with a space is one path: keep it whole for the path checks too
    q = r"\"[^\"]*\"|'(?:[^']|'')*'" if shell == "powershell" else r"\"[^\"]*\""
    # a PowerShell '' inside single quotes is one apostrophe: decode it before the containment check
    whole = [w[1:-1].replace("''", "'") if w[0] == "'" else w[1:-1] for w in re.findall(q, folded)
             if re.search(r"[\\/]", w) and _SPLIT.search(w[1:-1])]
    hits += _paths(words + whole, names, stems, bare, shell, wd)
    return hits


def _combos(names, stems, words, bare):
    """Classes that need two words together: a tool and its verb, flag or target."""
    hits, ws = [], set(words)
    if names & DOWNLOAD and (names & SINKS or any(
            _EXEC_EXT.search(w) and _name(w) not in DOWNLOAD for w in words)):
        hits.append((DOWNLOAD_EXEC, "download+run"))
    if "msiexec" in names and "://" in bare:
        hits.append((DOWNLOAD_EXEC, "msiexec-url"))
    if names & WEB and (_METHOD.search(bare) or stems & EGRESS_FLAGS or any(
            w.startswith("--data") for w in words)):
        hits.append((EGRESS, "web-send"))
    if names & DOWNLOAD and "upload" in bare:
        hits.append((EGRESS, "upload"))
    if "git" in names and "push" in ws:
        hits.append((EGRESS, "git-push"))
    if names & {"net", "net1"}:
        if ws & {"share", "use"}:
            hits.append((EGRESS, "net-share"))
        if ws & {"user", "localgroup", "group", "accounts"}:
            hits.append(("admin_identity", "net-user"))
    if "sc" in names and ws & {"create", "config", "failure"}:
        hits.append(("cmd_persistence", "sc"))
    if "msiexec" in names and ws & {"/x", "-x", "/uninstall", "-uninstall"}:
        hits.append(("cmd_uninstall", "msiexec"))
    if "winget" in names and ws & {"uninstall", "remove"}:
        hits.append(("cmd_uninstall", "winget"))
    return hits


def _paths(words, names, stems, bare, shell, wd):
    """Any path word in the JARVIS area; for a writing command, any target outside wd."""
    hits = [(OUTSIDE, "system:" + n) for n in sorted(names & SYSTEM_WRITERS)]
    write = bool(names & WRITERS or stems & WRITE_FLAGS)
    for t in _REDIRECT.findall(bare):
        if not t:
            hits.append((UNPARSEABLE, "redirect"))
        elif t[0] != "&" and t not in ("nul", "nul:", "$null"):
            write = True
    if write and names & CWD_CHANGERS:
        hits.append((OUTSIDE, "dynamic"))
    # a target computed at run time is no literal path: a (..) / @(..) subexpression or member access on ")"
    # anywhere in a writing command (quoted text too, so a nested shell cannot hide it), or any writer
    # downstream of a pipe, whose target can bind from pipeline input
    fed = [w for w in _SPLIT.split(bare.partition("|")[2]) if w]
    if (write and "(" in bare) or {_name(w) for w in fed} & WRITERS or {w.split(":", 1)[0] for w in fed} & WRITE_FLAGS:
        hits.append((OUTSIDE, "dynamic"))
    for i, w in enumerate(words):
        if w.startswith("-"):
            if ":" not in w:
                continue
            w = w.split(":", 1)[1]
        elif shell == "cmd" and _SWITCH.fullmatch(w):
            continue
        p = _parts(w, wd)
        if p is None:
            hits.append((UNPARSEABLE, "path"))
            continue
        # the secret rules on the path Windows opens (.. resolved); a store folder in any segment of an
        # operand, the last one too, so "copy gcloud loot" is caught; only the command name is exempt
        m = _SECRET.search("\\".join(p)) or _STORE_DIR.search("\\".join(p if i else p[:-1]))
        if m:
            hits.append(("cmd_secret_read", m.group(0)))
        if _in_area(p):
            hits.append((AREA, "path"))
        if write:
            if _area_parent(_cut(p)):
                hits.append((AREA, "parent"))
            elif p[:len(wd)] != wd:
                hits.append((OUTSIDE, "path"))
            if _DYNAMIC.search(w):
                hits.append((OUTSIDE, "dynamic"))
    return hits


# strict tokenizer (allowlist only): ONE command; a chain is refused before anything else is read
_CHAIN = frozenset("&|;\r\n")
_META = frozenset("<>$%!`^(){}[]@,=#+")  # redirection, expansion, escape, grouping, splat, assignment
_CMD_BUILTINS = _set("dir type copy md mkdir del erase rd rmdir move ren rename cd chdir echo set")
_P, _V, _G, _S = "path", "value", "glob", "switch"
_PF = {"-path": _P, "-literalpath": _P}
_READ0 = ("read", {}, ())
# shell -> folded command word -> (kind, {flag: role}, positional roles; ... repeats the role before it)
ALLOW = {
    "powershell": {
        **dict.fromkeys(("get-childitem", "dir"), ("list", {
            **_PF, "-filter": _G, "-recurse": _S, "-name": _S, "-file": _S, "-directory": _S}, (_P, _G))),
        **dict.fromkeys(("get-content", "type"), ("read", {**_PF, "-raw": _S}, (_P,))),
        **dict.fromkeys(("get-item", "test-path", "resolve-path"), ("read", _PF, (_P,))),
        **dict.fromkeys(("get-process", "get-service"), ("read", {"-name": _V}, (_V,))),
        **dict.fromkeys(("get-date", "whoami", "hostname", "systeminfo"), _READ0),
        "select-string": ("read", {"-pattern": _V, **_PF, "-simplematch": _S}, (_V, _P)),
        "measure-object": ("read", {"-line": _S, "-word": _S, "-character": _S}, ()),
        "new-item": ("write", {"-path": _P, "-itemtype": ("file", "directory"), "-value": _V}, (_P,)),
        "set-content": ("write", {**_PF, "-value": _V}, (_P, _V)),
        "out-file": ("write", {"-filepath": _P, "-literalpath": _P, "-inputobject": _V}, (_P,)),
        **dict.fromkeys(("mkdir", "md"), ("write", {"-path": _P}, (_P,))),
        **dict.fromkeys(("copy-item", "copy"), ("write", {**_PF, "-destination": _P}, (_P, _P))),
    },
    "cmd": {
        "dir": ("list", {"/s": _S, "/b": _S, "/w": _S, "/a": _S}, (_P, ...)),
        "type": ("read", {}, (_P, ...)),
        "where": ("read", {}, (_G, ...)),
        **dict.fromkeys(("whoami", "hostname", "systeminfo"), _READ0),
        **dict.fromkeys(("mkdir", "md"), ("write", {}, (_P, ...))),
        "copy": ("write", {"/y": _S}, (_P, _P)),
    },
}
_DEVICE = re.compile(r"(?:con|prn|aux|nul|clock|com\d|lpt\d)(?:\..*)?")
_RUNNABLE = re.compile(
    r"\.(?:exe|com|bat|cmd|vbs|vbe|js|jse|wsf|wsh|msc|scr|pif|cpl|hta|msi|lnk|url|scf|inf|reg|dll"
    r"|ps1|psm1|psd1|py|pyw|pyc)$"
)
_TOOLS = _set("whoami hostname ipconfig systeminfo where git python py")
_GIT_SUBS = _set("status log diff show")
_GIT_FLAGS = _set(
    "--short -s --porcelain --branch -b --oneline --stat --name-only --name-status --cached --staged"
    " --no-color --no-ext-diff -p --patch"
)
_GIT_N = re.compile(r"-\d{1,4}")
_GIT_REV = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
_APP = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}(?:\.exe)?")
_NOT_APPS = (SINKS | DOWNLOAD | WRITERS | SYSTEM_WRITERS | CWD_CHANGERS | _TOOLS
             | _set("control mmc conhost wt") | frozenset().union(*NAMES.values()))


def _tokens(text, shell):
    """[(word, quoted)] of ONE plain command, or None: no chain, redirection, expansion, escape or
    grouping; a quote only around a whole word, never empty or flag-like; the first word unquoted."""
    if any(c in _CHAIN for c in text):  # chain refusal
        return None
    if any(c in _META for c in text):
        return None
    quotes = "\"'" if shell == "powershell" else '"'
    out, i, n = [], 0, len(text)
    while i < n:
        if text[i] == " ":
            i += 1
        elif text[i] in quotes:
            j = text.find(text[i], i + 1)
            w = text[i + 1:j]
            if j < 0 or text[j + 1:j + 2] not in ("", " ") or not w or w[0] in "-/" or any(q in w for q in "\"'"):
                return None
            out.append((w, True))
            i = j + 1
        else:
            j = text.find(" ", i)
            j = n if j < 0 else j
            if any(q in text[i:j] for q in "\"'"):
                return None
            out.append((text[i:j], False))
            i = j
    return out if out and not out[0][1] else None


def _command(text, shell):
    """Folded words of ONE plain command (a cmd built-in's attached switch split off), or None."""
    toks = _tokens(text, shell)
    if toks is None:
        return None
    words = [(_fold(w), q) for w, q in toks]
    head = words[0][0]
    if shell == "cmd" and "/" in head and head.split("/", 1)[0] in _CMD_BUILTINS:
        name, *switches = head.split("/")
        words[:1] = [(name, False)] + [("/" + s, False) for s in switches]
    return words


def _spath(w, wd, kind):
    """Segments of a plain drive path word, or None. Wildcards only to list; a write or run target
    is strictly under wd and never in .git; a written file never gets a runnable or tool name."""
    v = w.replace("/", "\\")
    if ":" in v and not (_DRIVE.match(v) and ":" not in v[2:]):
        return None
    if (kind != "list" and _WILD.search(v)) or any(
            s not in (".", "..") and (s.rstrip(" .") != s or s.lstrip(" ") != s) for s in v.split("\\")):
        return None
    p = _parts(v, wd)
    if p is None or not _DRIVE.match(p[0] + "\\") or any(_DEVICE.fullmatch(s) for s in p[1:]):
        return None
    if p[:len(wd)] != wd or len(p) <= len(wd):  # strictly inside wd, for every kind (K172)
        return None
    if kind in ("write", "run") and any(s.startswith(".git") for s in p):
        return None
    if kind == "write" and (_RUNNABLE.search(p[-1]) or p[-1].split(".")[0] in _TOOLS):
        return None
    return p


def _role(pos, k):
    """Role of the k-th positional word: a trailing ... repeats the role before it; None past the end."""
    if pos[-1:] == (...,) and k >= len(pos) - 2:
        return pos[-2]
    return pos[k] if k < len(pos) else None


def _args(spec, args, shell, wd):
    """True when every word fits spec: known flags once each, positionals in their roles."""
    kind, flags, pos = spec
    mark = "-" if shell == "powershell" else "/"
    # PowerShell binds named flags first; the loose words fill the positional slots left unbound, so
    # with -Pattern named the first loose word of Select-String is its path (CDX F1)
    slots = list(pos)
    for w, *_ in args:
        role = flags.get(w) if w.startswith(mark) else None
        if role not in (None, _S) and role in slots and ... not in slots:
            slots.remove(role)
    pos = tuple(slots)
    seen, paths, k, i = set(), [], 0, 0
    while i < len(args):
        w, i = args[i][0], i + 1
        if shell == "cmd" and w.startswith("-"):
            return False
        if w.startswith(mark):
            if w in seen or w not in flags:
                return False
            seen.add(w)
            role = flags[w]
            if role == _S:
                continue
            if i >= len(args) or args[i][0].startswith(mark):
                return False
            w, i = args[i][0], i + 1
        else:
            role, k = _role(pos, k), k + 1
        if role == _P:
            p = _spath(w, wd, kind)
            if p is None:
                return False
            paths.append(p)
        elif role == _V and re.search(r"[\\/:~]", w) and _spath(w, wd, "read") is None:
            return False  # a value that might be a path counts as one: strictly inside wd or a card
        elif (role == _G or (role == _V and (_WILD.search(w) or re.search(r"[. ](?:[\\/]|$)", w)))) \
                and _spath(w, wd, "list") is None:
            return False  # a glob word, or a value with a wildcard or a Win32-stripped dot/space end, is a path (K178-2)
        elif role is None or (type(role) is tuple and w not in role) or (role == _G and any(c in w for c in "\\/:")):
            return False
    if kind == "list" and seen & {"-recurse", "/s"} and any(_area_parent(_cut(p)) for p in paths):
        return False  # a recursive listing never walks a folder that holds the JARVIS area
    return kind != "write" or (len(paths) == 2 if spec[2] == (_P, _P) else len(paths) >= 1)


def _git(vals, git_root, wd):
    """git status/log/diff/show with plain flags and revisions, only in the git work folder."""
    if _workdir(git_root) != wd or not vals or vals[0] not in _GIT_SUBS:
        return False
    return all(v in _GIT_FLAGS or _GIT_N.fullmatch(v) or _GIT_REV.fullmatch(v) for v in vals[1:])


def _launch(vals, apps):
    """Start-Process [-FilePath] <name> with <name> in the caller's app list; a bad list clears nothing."""
    if vals[:1] == ["-filepath"]:
        vals = vals[1:]
    if len(vals) != 1 or type(apps) not in (tuple, list, set, frozenset):
        return False
    allowed = set()
    for a in apps:
        f = _fold(a) if type(a) is str else ""
        if not _APP.fullmatch(f) or _name(f) in _NOT_APPS:
            return False
        allowed.add(f)
    return vals[0] in allowed


def _script(word, wd, record, ext):
    """A JARVIS-made script under wd that CMDRUN1's record says was classified silent line by line."""
    p = _spath(word, wd, "run")
    return (p is not None and p[-1].endswith(ext) and type(record) is ScriptRecord
            and record.lines_silent is True and _workdir(record.path) == p)


def _allow(text, shell, wd, apps=None, git_root=None, record=None):
    """The allowlist v1 entry ONE plain command matches, or None (a card)."""
    words = _command(text, shell)
    if not words:
        return None
    name, args = words[0][0], words[1:]
    vals = [w for w, _ in args]
    if name == "ipconfig":
        ok = vals in ([], ["/all"])
    elif name == "git":
        ok = _git(vals, git_root, wd)
    elif name in ("python", "py"):
        ok = len(vals) == 1 and _script(vals[0], wd, record, ".py")
    elif shell == "powershell" and name == "start-process":
        ok = _launch(vals, apps)
    elif shell == "powershell" and name.endswith(".ps1"):
        ok = not vals and _script(name, wd, record, ".ps1")
    else:
        spec = ALLOW[shell].get(name)
        ok = spec is not None and _args(spec, args, shell, wd)
    return name if ok else None


def shape_key(text, shell_kind, workdir) -> str | None:
    """Always None (K180): shell text is never promoted to silent; only a typed operation has a shape
    key (jarvis.typed_ops.shape_key). Never raises."""
    return None
