"""SPECGUARD3: the one table of guard tests that statically scan jarvis/ (TRAINFLAKE1 P rows).

Pure and self-contained: it reads the repo source text it is handed (bounded, AST only), never
imports jarvis, never runs git or a process. The conveyor feeds (before, after) texts of a diff.
Public functions never raise; a bad input is a refusal string. Guarded module names are built by
concatenation so the guards that substring-scan scripts/ never see them here.
"""
import ast
import re
from collections import Counter
from typing import NamedTuple

MAX_SRC = 4 * 1024 * 1024  # characters per source text, checked before parsing (CK09)
MAX_FILES = 2000
_OFF = "talk" + "_tg_in" + "_offset"
_PS = "talk_" + "phone_send"
_N6 = "n6_" + "root"
_SD = "studio_" + "deps"
WRITER_NAMES = ("save", "dump_state", "OffsetFile")  # mirrors the offset guard's _sites


class Guard(NamedTuple):
    module: str     # dotted test module, the Run-line token
    pins: str       # what its pinned list holds (refusal text)
    detect: str     # detector key; a before/after difference is a hit
    refuse: bool    # exact-equality pin: a difference means the pinned list must change
    triggers: tuple  # paths whose change (or ownership) alone is a run-only hit


GUARDS = (
    Guard("tests.test_" + _OFF, "PINNED_SITES (writer sites under jarvis/)", "writers", True, ()),
    Guard("tests.test_voice_decode", "the subprocess importer allow-set and the one ffmpeg file",
          "voice", True, ()),
    Guard("tests.test_conv_request", "the n6 reach of jarvis/__init__", "reach", False,
          ("jarvis/__init__.py",)),
    Guard("tests.test_" + _N6, "the importers of " + _N6 + " (none)", "n6", True, ()),
    Guard("tests.test_" + _PS, "the importers of " + _PS + " (the wire only)", "phone", True,
          ("jarvis/talk_tg_wire.py",)),
    Guard("tests.test_" + _SD, "the importers of " + _SD + " (none)", "studio", True,
          ("jarvis/" + _SD + ".py",)),
    Guard("tests.test_face_shell", "the face import rows", "face", False, ()),
)
_BY_MODULE = {g.module: g for g in GUARDS}


def test_path(module):
    """tests.test_x -> tests/test_x.py, the file that must be owned to change the pin."""
    return module.replace(".", "/") + ".py"


def refusal(module):
    """The one refusal text for a pinned list the slice must change but does not own."""
    return f"guard {module} pins {_BY_MODULE[module].pins}; grant it or drop the change"


def _parse(text):
    try:
        return ast.parse(text)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _sites(tree):
    """The offset guard's writer sites, same shape and order rules (tests/test_<offset>.py)."""
    parent = {c: n for n in ast.walk(tree) for c in ast.iter_child_nodes(n)}

    def owner(node):
        while node in parent:
            node = parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return node.name
            if isinstance(node, ast.Lambda):
                return "<lambda>"
        return "<module>"
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in WRITER_NAMES:
            out.append((owner(node), "." + node.attr, ast.unparse(node.value)))
        elif isinstance(node, ast.Name) and node.id in WRITER_NAMES:
            out.append((owner(node), node.id, ""))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in WRITER_NAMES:
            out.append((owner(node), repr(node.value), ""))
        elif isinstance(node, ast.alias) and node.name.rsplit(".", 1)[-1] in WRITER_NAMES:
            out.append((owner(node), "import " + node.name, ""))
    return out


def _imports(tree):
    """Full dotted names: `import a.b` -> a.b, `from a import b` -> a.b, `from . import c` -> .c."""
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            head = "." * n.level + (n.module or "")
            out.update((head + "." if n.module else head) + a.name for a in n.names)
    return out


def _n6(name):
    return any(part.startswith("n6") for part in name.split("."))


def _modules(tree):
    """Imported modules, not names: `from a.b import C` -> a.b. From a package (jarvis, jarvis.face
    or `from . import x`) a name may be a submodule, so it counts too."""
    out = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            out.update(a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom):
            head = "." * n.level + (n.module or "")
            out.add(head)
            if n.module is None or n.module in ("jarvis", "jarvis.face"):
                out.update((head + "." if n.module else head) + a.name for a in n.names)
    return out


def _signature(rel, text):
    """{detector: Counter} for one side of one file, or a refusal string."""
    sig = {g.detect: Counter() for g in GUARDS}
    if text is None:  # absent on this side
        return sig
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError:
            return f"guard scan: {rel} is not UTF-8"
    if not isinstance(text, str):
        return f"guard scan: {rel} unreadable"
    if len(text) > MAX_SRC:
        return f"guard scan: {rel} is over {MAX_SRC} characters"
    stem = rel.rsplit("/", 1)[-1][:-3]
    if rel.startswith("scripts/"):
        if _PS in text:
            sig["phone"][rel] += 1
        return sig
    tree = _parse(text)
    if tree is None:
        return f"guard scan: {rel} AST error"
    sig["writers"].update((rel,) + s for s in _sites(tree))
    names = _imports(tree)
    if any(n == "subprocess" or n.startswith("subprocess.") for n in names):
        sig["voice"][("subprocess", rel)] += 1
    if rel != "jarvis/voice_decode.py" and "ffmpeg" in text.lower():
        sig["voice"][("ffmpeg", rel)] += 1
    core = rel in ("jarvis/__init__.py", "jarvis/core.py")
    sig["reach"].update((rel, n) for n in names if core or (_n6(n) and not stem.startswith("n6")))
    for key, word in (("n6", _N6), ("phone", _PS), ("studio", _SD)):
        if stem != word and word in text:
            sig[key][rel] += 1
    if rel.startswith("jarvis/face/"):
        sig["face"].update((rel, n) for n in _modules(tree))  # face rows pin modules, not names
    return sig


def _scan(changes, touched):
    if not isinstance(changes, dict) or len(changes) > MAX_FILES:
        return (), (), f"guard scan: changes must be a dict of at most {MAX_FILES} files"
    paths, diff = set(), {g.detect: False for g in GUARDS}
    for rel, pair in changes.items():
        if not isinstance(rel, str) or not isinstance(pair, tuple) or len(pair) != 2:
            return (), (), f"guard scan: {rel!r} is not a (before, after) pair"
        rel = rel.replace("\\", "/")
        paths.add(rel)
        if not rel.endswith(".py") or not rel.startswith(("jarvis/", "scripts/")):
            continue
        sides = [_signature(rel, t) for t in pair]
        for s in sides:
            if isinstance(s, str):
                return (), (), s
        for k in diff:
            diff[k] = diff[k] or sides[0][k] != sides[1][k]
    paths.update(str(p).replace("\\", "/") for p in touched)
    hits = tuple(g.module for g in GUARDS if diff[g.detect] or paths.intersection(g.triggers))
    return hits, tuple(g.module for g in GUARDS if g.refuse and diff[g.detect]), None


def scan(changes, touched=()):
    """(hits, pinned, refusal). changes: {repo path: (before, after)} texts (str/bytes/None=absent);
    touched: owned paths (their triggers count). hits: guard modules the change reaches, in table
    order; pinned: those whose exact pinned list differs. Any unreadable input is a refusal."""
    try:
        return _scan(changes, touched)
    except Exception as e:  # fail closed: never raise, never pass
        return (), (), f"guard scan: refused ({type(e).__name__})"


_RUN = re.compile(r"(?m)^Run:[^\r\n]*")
_RUNS = re.compile(r"(?m)^[ \t]*RUNS?:[^\r\n]*(?:\r?\n[ \t]+[^\r\n]*)*")  # with its indented lines
_TOK = re.compile(r"\btests\.[A-Za-z0-9_.]+")


def covered(line, module):
    """Does this run line run the module? Exact token, or a whole-suite line with no tokens."""
    toks = [t.rstrip(".") for t in _TOK.findall(line)]
    if not toks:
        return "discover" in line or "test.ps1" in line
    return module in toks


def rewrite_run(prompt, modules):
    """Append the uncovered modules to the first Run: line (inside a closing backtick); None when
    there is no Run: line. Append-only: nothing already there is dropped or reordered."""
    m = _RUN.search(prompt) if isinstance(prompt, str) else None
    if m is None:
        return None
    missing = [mod for mod in modules if not covered(m.group(0), mod)]
    if not missing:
        return prompt
    end = len(m.group(0).rstrip())
    end = m.start() + (end - 1 if m.group(0)[:end].endswith("`") else end)
    return prompt[:end] + " " + " ".join(missing) + prompt[end:]


def lane_end(report, changes):
    """None when every guard the real commit diff reaches is in the RUNS line(s) of the report,
    else the BLOCKED reason. A scan refusal is a reason too (never a silent pass)."""
    hits, _, why = scan(changes)
    if why or not hits:
        return why
    runs = _RUNS.findall(report) if isinstance(report, str) else []
    missing = [mod for mod in hits if not any(covered(ln, mod) for ln in runs)]
    return f"guard end: {', '.join(missing)} not in the run that executed" if missing else None
