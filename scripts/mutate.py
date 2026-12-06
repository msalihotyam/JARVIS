"""MUTATE: run one or more mutations in a throwaway detached worktree (stdlib only).

    python scripts/mutate.py --file <repo-relative> --old <exact text> --new <text>
                             --tests <id> [<id> ...] [--base <sha>] [--label <lane>]
    python scripts/mutate.py --spec specs.json [--base <sha>] [--label <lane>]
        (specs.json: a list of {"name", "file", "old", "new", "tests"})

Per run: ``git worktree add --detach <TEMP>/mut-<label>-<pid> <base>``; each
mutation must match exactly once; the unmutated targeted tests must pass first
(one baseline per distinct test list); the mutated bytes are written, ONLY the
named unittest ids run (never the suite), the bytes are restored and checked
(equal, ``git status --porcelain`` empty); the worktree is removed WITHOUT
``--force`` in a finally (also on Ctrl-C). Per mutation: CAUGHT / MISSED /
NOT APPLIED / ERROR-CAUGHT (an import or syntax error, not an assertion).
Exit: 0 all CAUGHT, 1 any MISSED, 2 any NOT APPLIED, 3 baseline red, restore
or cleanup failed ("SCRATCH LEFT: <path>"). Highest applicable code wins.
No network, no commit or push, never data/ or uv.lock, files over 64 MiB refused.

Guard-line mode (MUTATE1):

    python scripts/mutate.py --guards --base <sha-or-worktree> --head <sha-or-worktree>
                             --tests <id> [<id> ...] [--max 10] [--budget-s 300] [--label <lane>]

Each guard line ADDED in ``git diff <base> <head>`` (see guard_lines) becomes one
mutation that replaces it with ``pass``, run by the machinery above at <head>.
A worktree --head includes its uncommitted (not ignored) files through an
unreferenced snapshot commit built in a temporary index: no ref, index or file
of that worktree changes. More guards than --max: every k-th (sorted by path,
line), "sampled N of M". --budget-s stops starting new mutations ("NOT RUN
(budget)"). Last line: "GUARDS: caught X, missed Y, not applied Z, not run W"
(caught includes ERROR-CAUGHT); "GUARDS: none" (exit 0, no worktree) when the
diff adds no guard. Exit codes as above; a refused input is one line, exit 3.

The git-safety probe set (fake_git, grid, interleave, fake_clock, fake_scandir,
bad_values, sparse_file, held_file_replace) is at the end of this file.
"""

import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tokenize
from pathlib import Path

MAX_BYTES = 64 * 1024 * 1024  # C11
_FORBIDDEN_TOP = {"data"}
_FORBIDDEN_NAMES = {"uv.lock"}
_ID = re.compile(r"^(?:FAIL|ERROR): (.+)$", re.M)


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, encoding="utf-8", errors="replace")


def check_target(root, rel):
    """Return (path, None) for a mutable file inside root, else (None, reason)."""
    root = Path(root).resolve()
    try:
        path = (root / rel).resolve()
        parts = path.relative_to(root).parts
    except (ValueError, OSError):
        return None, "file escapes the worktree"
    if not parts or parts[0] in _FORBIDDEN_TOP or parts[-1] in _FORBIDDEN_NAMES:
        return None, "file is protected (data/ or uv.lock)"
    if not path.is_file():
        return None, "file not found"
    if path.stat().st_size > MAX_BYTES:
        return None, "file over 64 MiB"
    return path, None


def apply_text(data, old, new):
    """Return (mutated bytes, None) or (None, reason); old must match exactly once."""
    if not old or old == new:
        return None, "old is empty or equals new"
    o, n = old.encode(), new.encode()
    if data.count(o) == 0 and b"\r\n" in data:  # CRLF checkout of an LF-written old
        o, n = o.replace(b"\n", b"\r\n"), n.replace(b"\n", b"\r\n")
    count = data.count(o)
    if count != 1:
        return None, f"{count} matches"
    return data.replace(o, n), None


def run_tests(python, scratch, ids, pyc, timeout):
    """Run only the named unittest ids; return (returncode, output). Timeout = (-1, ...)."""
    env = dict(os.environ, PYTHONPYCACHEPREFIX=str(pyc), PYTHONDONTWRITEBYTECODE="1")
    try:
        p = subprocess.run([python, "-m", "unittest", *ids], cwd=str(scratch), env=env,
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        return -1, "timeout"
    return p.returncode, (p.stderr or "") + (p.stdout or "")


def classify(rc, out):
    """('PASS'|'CAUGHT'|'ERROR-CAUGHT', detail) for one mutated run."""
    if rc == 0:
        return "PASS", ""
    if rc == -1:
        return "ERROR-CAUGHT", "timeout"
    ids = [m.group(1)[:80] for m in _ID.finditer(out)]
    broken = ("_FailedTest" in out or "Ran 0 tests" in out
              or (re.search(r"SyntaxError|IndentationError", out) and "AssertionError" not in out))
    if broken or not ids:
        return "ERROR-CAUGHT", "import/syntax error or no tests ran"
    m = re.search(r"FAILED \((.*?)\)", out)
    return "CAUGHT", f"failures={len(ids)} ({m.group(1) if m else '?'}) by " + "; ".join(ids[:5])


def _restore(path, original, scratch):
    path.write_bytes(original)
    st = _git(scratch, "status", "--porcelain", "--untracked-files=all").stdout.strip()
    return path.read_bytes() == original and not st


def _body(repo, specs, base, scratch, python, timeout, out, stop=None):
    sha = _git(repo, "rev-parse", "--verify", base + "^{commit}")
    if sha.returncode:
        out(f"BASE NOT FOUND: {base}")
        return 3
    code = 0
    baselines = set()
    add = _git(repo, "worktree", "add", "--detach", str(scratch), sha.stdout.strip())
    if add.returncode:
        out("WORKTREE ADD FAILED: " + add.stderr.strip()[:200])
        return 3
    with tempfile.TemporaryDirectory(prefix="mut-pyc-") as pyc:
        for i, spec in enumerate(specs, 1):
            name, ids = spec.get("name") or f"M{i}", list(spec.get("tests") or [])
            if stop is not None and stop():  # --guards budget: start no new mutation
                out(f"{name} NOT RUN (budget)")
                continue
            path, why = check_target(scratch, spec.get("file", ""))
            mutated = None
            if path and not ids:
                why = "no tests named"
            elif path:
                original = path.read_bytes()
                mutated, why = apply_text(original, spec.get("old", ""), spec.get("new", ""))
            if mutated is None:
                out(f"{name} NOT APPLIED: {why}")
                code = max(code, 2)
                continue
            if tuple(ids) not in baselines:
                rc, text = run_tests(python, scratch, ids, Path(pyc) / f"b{i}", timeout)
                if rc:
                    out(f"{name} BASELINE RED: " + "; ".join(_ID.findall(text)[:5])[:300])
                    return 3
                baselines.add(tuple(ids))
            try:
                path.write_bytes(mutated)
                rc, text = run_tests(python, scratch, ids, Path(pyc) / f"m{i}", timeout)
            finally:
                ok = _restore(path, original, scratch)
            out(f"{name} RESTORED: {ok}")
            if not ok:
                return 3
            verdict, detail = classify(rc, text)
            if verdict == "PASS":
                out(f"{name} MISSED")
                code = max(code, 1)
            else:
                out(f"{name} {verdict} {detail}".rstrip())
    return code


def run_specs(repo, specs, base="HEAD", label="mut", python=None, scratch_root=None,
              timeout=600, out=print, stop=None):
    """Run the specs in one scratch worktree; return the exit code."""
    scratch = Path(scratch_root or tempfile.gettempdir()) / f"mut-{label}-{os.getpid()}"
    try:
        code = _body(repo, specs, base, scratch, python or sys.executable, timeout, out, stop)
    finally:
        if scratch.exists():
            _git(repo, "worktree", "remove", str(scratch))  # never --force
        left = scratch.exists()
        if left:
            out(f"SCRATCH LEFT: {scratch}")  # the operator decides; no rmtree of unknown paths
    return 3 if left else code


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    if "--guards" in argv:
        return guards_main(argv)
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--file")
    ap.add_argument("--old")
    ap.add_argument("--new")
    ap.add_argument("--tests", nargs="+")
    ap.add_argument("--spec", help="JSON list of {name,file,old,new,tests}")
    ap.add_argument("--base", default="HEAD")
    ap.add_argument("--label", default="mut")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--scratch-root")
    ap.add_argument("--python")
    ap.add_argument("--timeout", type=int, default=600)
    a = ap.parse_args(argv)
    if a.spec:
        specs = json.loads(Path(a.spec).read_text(encoding="utf-8"))
    elif a.file and a.old is not None and a.new is not None and a.tests:
        specs = [{"file": a.file, "old": a.old, "new": a.new, "tests": a.tests}]
    else:
        ap.error("give --spec, or --file --old --new --tests")
    top = _git(a.repo, "rev-parse", "--show-toplevel")
    if top.returncode:
        print("NOT A GIT REPO")
        return 3
    try:
        return run_specs(top.stdout.strip(), specs, a.base, a.label, a.python,
                         a.scratch_root, a.timeout)
    except KeyboardInterrupt:
        print("INTERRUPTED (scratch cleaned up)")
        return 3


# --- guard-line mode (MUTATE1) ---
_HUNK = re.compile(r"@@ -[0-9]{1,9}(?:,[0-9]{1,9})? \+([0-9]{1,9})(?:,[0-9]{1,9})? @@")  # bounded: int() never raises
_GUARD = ("raise ", "return Refused(")
_IF_BODY = re.compile(r"raise |return Refused\(|return None\s*,")
_HEX = re.compile(r"[0-9a-fA-F]{7,40}")
_TEST_ID = re.compile(r"tests(?:\.[A-Za-z0-9_]+)+")
_LABEL = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SNAP_ENV = {"GIT_AUTHOR_NAME": "mutate", "GIT_AUTHOR_EMAIL": "mutate@localhost",
             "GIT_COMMITTER_NAME": "mutate", "GIT_COMMITTER_EMAIL": "mutate@localhost"}


def _open(text):
    """True while text is an unfinished statement (open bracket, string or backslash)."""
    try:
        for _ in tokenize.generate_tokens(io.StringIO(text + "\n").readline):
            pass
    except (tokenize.TokenError, SyntaxError, ValueError):  # NUL / surrogates: not a closed statement
        return True
    return False


def _indent(line):
    return len(line) - len(line.lstrip())


def _next_added(rows, k):
    """Index of the next added row after k ('-' rows skipped); None at a context row or hunk end."""
    for x in range(k + 1, len(rows)):
        if rows[x][0] != "-":
            return x if rows[x][0] == "+" else None
    return None


def _stmt(rows, k):
    """(text, last row index) of the statement at added row k, joined over added rows while open."""
    lines = [rows[k][2]]
    while len(lines) < 50 and _open("\n".join(lines)):  # cap: re-tokenizing an ever-open join is cubic
        nxt = _next_added(rows, k)
        if nxt is None:
            break
        k = nxt
        lines.append(rows[k][2])
    return "\n".join(lines), k


def _is_if(text):
    """True for a closed ``if ...:`` header; comments ignored, brackets may span lines."""
    skip = (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER)
    try:
        toks = [t.string for t in tokenize.generate_tokens(io.StringIO(text.strip() + "\n").readline)
                if t.type not in skip]
    except (tokenize.TokenError, SyntaxError, ValueError):
        return False
    return len(toks) > 2 and toks[0] == "if" and toks[-1] == ":"


def guard_lines(diff_text):
    """[(path, line_no, text)] of guard lines ADDED by a ``git diff`` (a/ b/ prefixes).

    Only *.py files outside top-level tests/. A guard is an added line whose stripped
    text starts with "raise " or "return Refused(", or the body of an added ``if ...:``
    header (a trailing comment and a bracketed multi-line condition allowed) when the next added line of the same hunk ('-' lines skipped, a context line
    stops the search) is deeper and is a raise / return Refused( / ``return None, why``;
    the body is the entry (one per line). A statement left open by brackets continues
    over the following added lines; text is those lines joined by "\\n" (still open
    when the diff does not close it). line_no is in the new file; sorted by path, line.
    """
    if not isinstance(diff_text, str):
        return []
    hunks, path, rows, header, no = [], None, None, False, 0
    for raw in diff_text.splitlines():
        if raw.startswith("diff --git "):
            path, rows, header = None, None, True
        elif header and raw.startswith("+++ "):
            p = raw[4:].strip().replace("\\", "/")
            keep = p.startswith("b/") and p.endswith(".py") and p.split("/")[1] != "tests"
            path = p[2:] if keep else None  # shortcut: git-quoted (non-ASCII) paths are skipped
        elif raw.startswith("@@ "):
            header, m = False, _HUNK.match(raw)
            rows = [] if (path and m) else None
            if rows is not None:
                hunks.append((path, rows))
                no = int(m.group(1))
        elif rows is not None and raw[:1] in ("", " ", "+", "-"):
            kind = raw[:1] or " "
            rows.append((kind, None if kind == "-" else no, raw[1:]))
            no += kind != "-"
    found = {}
    for path, rows in hunks:
        for i, (kind, _, text) in enumerate(rows):
            s, target = text.strip(), None
            if kind != "+":
                continue
            if s.startswith(_GUARD):
                target = i
            elif s.startswith("if"):
                header, end = _stmt(rows, i)
                j = _next_added(rows, end)
                if (_is_if(header) and j is not None and _indent(rows[j][2]) > _indent(text)
                        and _IF_BODY.match(rows[j][2].strip())):
                    target = j
            if target is None:
                continue
            found[(path, rows[target][1])] = _stmt(rows, target)[0]
    return sorted((p, n, t) for (p, n), t in found.items())


class _Refused(Exception):
    pass


class _Args(argparse.ArgumentParser):
    def error(self, message):
        raise _Refused(message)  # never SystemExit: guards_main answers one line, exit 3


def _refuse(why):
    print("REFUSED: " + why)  # never echoes the input (it may hold CR/LF or controls)
    return 3


def _int(value, lo, hi):
    if not re.fullmatch(r"[0-9]{1,6}", value or ""):  # ASCII digits only: no "1_0", no U+0661
        return None
    n = int(value)
    return n if lo <= n <= hi else None


def _snapshot(wt):
    """Commit-ish of worktree wt with its uncommitted, not-ignored files: an unreferenced
    commit built in a temporary index, so no ref, index or file of wt changes."""
    with tempfile.TemporaryDirectory(prefix="mut-idx-") as tmp:
        env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / "index"), **_SNAP_ENV)

        def g(*args):
            return subprocess.run(["git", *args], cwd=str(wt), env=env, capture_output=True,
                                  text=True, encoding="utf-8", errors="replace")

        head = g("rev-parse", "--verify", "HEAD^{commit}").stdout.strip()
        if not head or g("read-tree", head).returncode or g("add", "-A").returncode:
            return None
        tree = g("write-tree").stdout.strip()
        if not tree or tree == g("rev-parse", head + "^{tree}").stdout.strip():
            return head if tree else None
        snap = g("commit-tree", tree, "-p", head, "-m", "mutate --guards snapshot (unreferenced)")
        return snap.stdout.strip() or None


def _resolve(repo, value, common, head):
    """sha for 7-40 hex, or for a worktree root of this repo (head: with uncommitted work)."""
    if _HEX.fullmatch(value):
        return _git(repo, "rev-parse", "--verify", "--quiet", value + "^{commit}").stdout.strip() or None
    if not os.path.isdir(value):  # network/device paths were refused in guards_main
        return None
    r = _git(value, "rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir")
    lines = r.stdout.splitlines()
    if (r.returncode or len(lines) != 2 or Path(lines[0]).resolve() != Path(value).resolve()
            or Path(lines[1]).resolve() != common):
        return None
    if head:
        return _snapshot(value)
    return _git(value, "rev-parse", "--verify", "HEAD^{commit}").stdout.strip() or None


def guards_main(argv, clock=time.monotonic):
    """--guards mode; returns the exit code. A refused input is one line and exit 3."""
    if not isinstance(argv, (list, tuple)) or not all(isinstance(x, str) for x in argv):
        return _refuse("arguments must be strings")
    ap = _Args(prog="mutate.py --guards", add_help=False, allow_abbrev=False)
    ap.add_argument("--guards", action="store_true")
    ap.add_argument("--tests", nargs="+")
    for opt, default in (("--base", None), ("--head", None), ("--max", "10"), ("--budget-s", "300"),
                         ("--label", "guards"), ("--repo", "."), ("--scratch-root", None)):
        ap.add_argument(opt, default=default)
    try:
        a = ap.parse_args(argv)
    except _Refused:
        return _refuse("unknown or malformed argument (--guards takes --base --head --tests "
                       "--max --budget-s --label --repo --scratch-root)")
    ids = a.tests or []
    if not a.base or not a.head:
        return _refuse("--base and --head are required")
    if not 1 <= len(ids) <= 50 or not all(_TEST_ID.fullmatch(t) for t in ids):
        return _refuse(r"--tests takes 1..50 ids matching ^tests(\.[A-Za-z0-9_]+)+$")
    if _int(a.max, 1, 100) is None:
        return _refuse("--max is an int 1..100")
    if _int(a.budget_s, 10, 3600) is None:
        return _refuse("--budget-s is an int 10..3600")
    if not _LABEL.fullmatch(a.label):
        return _refuse("--label is 1..64 of [A-Za-z0-9_-]")
    for opt in ("repo", "base", "head", "scratch_root"):
        n = (getattr(a, opt) or "").strip().replace("\\", "/")
        if "\0" in n or n.startswith(("//", "/??/")):  # UNC / device / NT path in any slash mix: never reaches the OS
            return _refuse(f"--{opt.replace('_', '-')} is a network or device path or holds NUL")
    try:
        return _guards(a, ids, clock)
    except OSError:
        return _refuse("git could not be run")


def _guards(a, ids, clock):
    if not os.path.isdir(a.repo) or _git(a.repo, "rev-parse", "--show-toplevel").returncode:
        return _refuse("--repo is not a git repo")
    top = _git(a.repo, "rev-parse", "--show-toplevel").stdout.strip()
    common = Path(_git(top, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()).resolve()
    base = _resolve(top, a.base, common, head=False)
    if not base:
        return _refuse("--base is not a commit (7-40 hex) or a worktree root of this repo")
    head = _resolve(top, a.head, common, head=True)
    if not head:
        return _refuse("--head is not a commit (7-40 hex) or a worktree root of this repo")
    diff = _git(top, "diff", "--no-color", "--no-ext-diff", "--src-prefix=a/", "--dst-prefix=b/", base, head)
    if diff.returncode:
        return _refuse("git diff failed")
    found = guard_lines(diff.stdout)
    if not found:
        print("GUARDS: none")
        return 0
    total, cap = len(found), _int(a.max, 1, 100)
    if total > cap:  # deterministic: every k-th of the (path, line) order
        found = [found[i * total // cap] for i in range(cap)]
        print(f"sampled {cap} of {total}")
    tally = dict.fromkeys(("caught", "missed", "not applied", "not run"), 0)
    specs = []
    for i, (path, no, text) in enumerate(found, 1):
        name = f"G{i} {path}:{no}"
        if _open(text):  # replacing part of a statement is a SyntaxError, a false "caught"
            print(f"{name} NOT APPLIED: multi-line guard not closed in the diff")
            tally["not applied"] += 1
            continue
        indent = text[:_indent(text)]
        # "\n" anchors: a guard must match a whole line, not the tail of a deeper one.
        # shortcut: a guard on line 1 is NOT APPLIED (0 matches); fine for real modules.
        specs.append({"name": name, "file": path, "old": "\n" + text + "\n",
                      "new": "\n" + indent + "pass\n", "tests": list(ids)})
    names = [s["name"] + " " for s in specs]
    verdicts = (("ERROR-CAUGHT", "caught"), ("CAUGHT", "caught"), ("MISSED", "missed"),
                ("NOT APPLIED", "not applied"), ("NOT RUN", "not run"))

    def out(line):
        if line.endswith(" RESTORED: True"):
            return  # one line per mutation; a failed restore still prints
        print(line)
        for nm in names:
            if line.startswith(nm):
                key = next((k for v, k in verdicts if line[len(nm):].startswith(v)), None)
                if key:
                    tally[key] += 1

    t0, budget = clock(), _int(a.budget_s, 10, 3600)

    def spent():
        return clock() - t0 >= budget

    code = 2 if tally["not applied"] else 0
    if specs:
        try:
            code = max(code, run_specs(top, specs, head, a.label, None, a.scratch_root, out=out, stop=spent))
        except KeyboardInterrupt:
            print("INTERRUPTED (scratch cleaned up)")
            code = 3
    print("GUARDS: caught {caught}, missed {missed}, not applied {not applied}, "
          "not run {not run}".format(**tally))
    return code


# --- git-safety probe set: importable helpers for hand-built review probes ---
BAD_VALUES = (0, -1, True, 1.5, "1", None, float("nan"), 2**33)


def bad_values():
    """Values a numeric input must refuse (fail closed): zero, negative, bool, float, str, None, NaN, huge."""
    return list(BAD_VALUES)


def fake_git(rc=0, out="", err=""):
    """A git-runner stand-in returning CompletedProcess(rc, out, err); .calls records every argv."""
    def fake(*args, **kwargs):
        fake.calls.append((args, kwargs))
        return subprocess.CompletedProcess(args, rc, out, err)
    fake.calls = []
    return fake


def grid(labels, cases=("keep", "lower", "upper", "title", "swapcase"), prefixes=("",), seps=("",)):
    """Every prefix + sep + case(label) form: feed it to a gate and expect one verdict for all."""
    out = []
    for lab in labels:
        for case in cases:
            text = lab if case == "keep" else getattr(lab, case)()
            out.extend(pre + sep + text for pre in prefixes for sep in seps)
    return out


def interleave(fn, at, inject):
    """Wrap fn: on its at-th call (1-based) run inject() first, then fn (forces a race window)."""
    def wrapper(*args, **kwargs):
        wrapper.calls += 1
        if wrapper.calls == at:
            inject()
        return fn(*args, **kwargs)
    wrapper.calls = 0
    return wrapper


def fake_clock(step=1.0, start=0.0):
    """A now() that advances by step on every call (never reads the wall clock)."""
    t = [start - step]

    def now():
        t[0] += step
        return t[0]
    return now


def fake_scandir(tree):
    """scandir stand-in over a dict tree: {name: {...subdir} | int size}; keys of path parts via '/'."""
    from types import SimpleNamespace

    def scandir(path="."):
        node = tree
        for part in [p for p in str(path).replace("\\", "/").split("/") if p not in ("", ".")]:
            node = node[part]
        for name, val in node.items():
            is_dir = isinstance(val, dict)
            yield SimpleNamespace(
                name=name, path=f"{path}/{name}", is_dir=lambda follow_symlinks=True, d=is_dir: d,
                is_file=lambda follow_symlinks=True, d=is_dir: not d,
                is_symlink=lambda: False,
                stat=lambda follow_symlinks=True, v=val: SimpleNamespace(st_size=0 if is_dir else v))
    return scandir


def sparse_file(path, size):
    """Create a file of `size` bytes with os.truncate (never writes data); C11 caps size at 64 MiB + 1."""
    if size > MAX_BYTES + 1:
        raise ValueError("C11: never create a file past 64 MiB + 1")
    with open(path, "wb"):
        pass
    os.truncate(path, size)
    return path


def held_file_replace(directory):
    """Hold a file open, os.replace another over it; return (replaced, winerror, errno)."""
    d = Path(directory)
    victim, other = d / "held.txt", d / "other.txt"
    victim.write_text("held", encoding="utf-8")
    other.write_text("other", encoding="utf-8")
    with open(victim, "rb"):
        try:
            os.replace(other, victim)
        except OSError as exc:
            return False, getattr(exc, "winerror", None), exc.errno
    return True, None, None


if __name__ == "__main__":
    sys.exit(main())
