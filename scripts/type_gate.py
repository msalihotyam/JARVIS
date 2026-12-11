"""TRAINGUARD1B: the CI "types" job, run locally on a train's changed files (stdlib only).

--install (operator, ONCE; the one network step): build/typegate_venv with basedpyright==1.40.2 from PyPI,
  recorded in build/typegate_venv/typegate.json, one events.jsonl-style line appended to install.log.
--check FILES...: the FILES listed in scripts/type_gate.txt go through that venv's
  `basedpyright --level error`, GITHUB_ACTIONS removed from the child env (as in CI). Not installed ->
  "type gate skipped: <reason>" and exit 0 (the train still goes to CI; never a silent pass). No network.
The venv lives in the MAIN checkout's build/, so an INT lane's worktree finds the operator's install.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

VERSION = "1.40.2"
CAP = 64 * 1024  # typegate.json and type_gate.txt are a few hundred bytes
TIMEOUT_S = 900
HERE = Path(__file__).resolve().parents[1]
SKIP = "type gate skipped: "
NONE = "type gate: no listed files"
LISTED = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./-]*\.py")
SUMMARY = re.compile(r"\b\d+ errors?, \d+ warnings?")


def main_checkout(here):
    """A linked worktree's .git file points at <main>/.git/worktrees/<name> (as conveyor_api.main_checkout)."""
    try:
        g = Path(here) / ".git"
        if g.is_file():
            m = re.match(r"gitdir:\s*(.+)", g.read_text(encoding="utf-8").strip())
            if m:
                return (Path(here) / m.group(1).strip()).resolve().parents[2]
    except (OSError, ValueError, IndexError):
        pass  # unreadable: the checkout itself, which has no venv -> "skipped", never green
    return Path(here)


def venv_dir(here=HERE):
    return main_checkout(here) / "build" / "typegate_venv"


def read_capped(path, cap=CAP):
    """The bytes of a regular file of at most `cap` bytes, else None (missing, a directory, too big, unreadable)."""
    try:
        p = Path(path)
        if not p.is_file():
            return None
        with open(p, "rb") as f:
            data = f.read(cap + 1)
    except (OSError, ValueError):
        return None
    return data if len(data) <= cap else None


def _pairs(pairs):
    if len({k for k, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _constant(name):
    raise ValueError(f"not JSON: {name}")


def load_list(path):
    """(frozenset of repo paths, None) from scripts/type_gate.txt, or (None, reason)."""
    data = read_capped(path)
    if data is None:
        return None, "scripts/type_gate.txt missing, too big or unreadable"
    try:
        lines = [ln.strip() for ln in data.decode("utf-8-sig").splitlines() if ln.strip()]
    except UnicodeDecodeError:
        return None, "scripts/type_gate.txt is not UTF-8"
    if not lines:
        return None, "scripts/type_gate.txt is empty"  # CI's types job fails on an empty list too
    if not all(LISTED.fullmatch(ln) and ".." not in ln.split("/") for ln in lines):
        return None, "scripts/type_gate.txt has a line that is not a repo .py path"
    return frozenset(lines), None


def load_record(venv):
    """(typegate.json dict, None) when the pinned version is installed, else (None, skip reason)."""
    if not Path(venv).is_dir():
        return None, "no venv at build/typegate_venv (operator: python scripts/type_gate.py --install, once)"
    data = read_capped(Path(venv) / "typegate.json")
    if data is None:
        return None, "build/typegate_venv/typegate.json missing, too big or unreadable"
    try:
        rec = json.loads(data.decode("utf-8-sig"), object_pairs_hook=_pairs, parse_constant=_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "build/typegate_venv/typegate.json is not valid JSON"
    if not isinstance(rec, dict) or type(rec.get("version")) is not str:
        return None, "build/typegate_venv/typegate.json has no version"
    if rec["version"] != VERSION:
        return None, f"installed basedpyright is not {VERSION}"
    return rec, None


def exe_in(venv):
    return Path(venv) / ("Scripts/basedpyright.exe" if os.name == "nt" else "bin/basedpyright")


def run_child(cmd, env, cwd):
    """(exit code, decoded stdout+stderr) of cmd; OSError / TimeoutExpired propagate to the caller."""
    p = subprocess.run(cmd, env=env, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       timeout=TIMEOUT_S, check=False)
    return p.returncode, p.stdout.decode("utf-8", errors="replace")


def child_env(environ):
    """CI clears GITHUB_ACTIONS (INT125-AFX: with it set basedpyright fails on warnings); Windows names ignore case."""
    return {k: v for k, v in environ.items() if k.upper() != "GITHUB_ACTIONS"}


def summary(out, rc):
    """basedpyright's "N errors, N warnings, N notes" line (ASCII-safe), else its last line, else the exit code."""
    lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
    hit = [ln for ln in lines if SUMMARY.search(ln)]
    line = (hit or lines or [f"basedpyright exit {rc}"])[-1]
    return line.encode("ascii", "replace").decode("ascii")[:300]


def pick(files, listed, root):
    """The given files that scripts/type_gate.txt lists and that exist (a deleted file is not checked), in order."""
    out = []
    for f in files:
        if not isinstance(f, str):
            continue
        p = f.replace("\\", "/")
        while p.startswith("./"):
            p = p[2:]
        if p in listed and p not in out and (Path(root) / p).is_file():
            out.append(p)
    return out


def check(files, root=HERE, venv=None, environ=None, run=None, say=print):
    """CI's types job on the listed ones among `files`; returns the exit code (0 also for skipped), never raises."""
    try:
        listed, why = load_list(Path(root) / "scripts" / "type_gate.txt")
        if why:
            say(f"type gate refused: {why}")
            return 2
        picked = pick(files if isinstance(files, (list, tuple)) else [], listed, root)
        if not picked:
            say(NONE)
            return 0
        venv = Path(venv) if venv is not None else venv_dir(root)
        _, why = load_record(venv)
        if why is None and not exe_in(venv).is_file():
            why = "basedpyright not found in build/typegate_venv"
        if why:
            say(SKIP + why)
            return 0
        rc, out = (run or run_child)([str(exe_in(venv)), "--level", "error", *picked],
                                     child_env(os.environ if environ is None else environ), str(root))
        rc = rc if type(rc) is int else 2
        say(summary(out if isinstance(out, str) else "", rc))
        return rc
    except (OSError, ValueError, subprocess.SubprocessError) as e:  # a venv that cannot run blocks, never passes
        say(f"type gate error: {type(e).__name__}")
        return 2


def iso(t):
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(t))


def _write_json(path, rec):
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def install(venv=None, run=None, now=time.time, say=print):
    """Operator step, run ONCE (the one network step): the venv, pinned basedpyright, typegate.json, install.log."""
    venv = Path(venv) if venv is not None else venv_dir()
    run = run or run_child
    py = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    rc, sha = 1, None
    try:
        for cmd in ([sys.executable, "-m", "venv", str(venv)],
                    [str(py), "-m", "pip", "install", "--disable-pip-version-check", f"basedpyright=={VERSION}"]):
            rc, _ = run(cmd, dict(os.environ), str(HERE))
            if rc != 0:
                break
        record = next(venv.glob(f"**/basedpyright-{VERSION}.dist-info/RECORD"), None) if rc == 0 else None
        if record is not None and exe_in(venv).is_file():
            sha = hashlib.sha256(record.read_bytes()).hexdigest()
            _write_json(venv / "typegate.json", {"version": VERSION, "sha256": sha, "at": iso(now())})
        elif rc == 0:
            rc = 1  # pip said ok but the pinned dist-info or the exe is not there
        venv.mkdir(parents=True, exist_ok=True)
        with open(venv / "install.log", "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": iso(now()), "event": "typegate_install", "version": VERSION,
                                "sha256": sha, "rc": rc}) + "\n")
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        say(f"type gate install failed: {type(e).__name__}")
        return 1
    say(f"type gate installed: basedpyright {VERSION}" if rc == 0 else f"type gate install failed: exit {rc}")
    return 0 if rc == 0 else 1


def main(argv=None, say=print):
    p = argparse.ArgumentParser(description="Local copy of the CI types job for a train's changed files.")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--install", action="store_true", help="operator, once: build/typegate_venv (network)")
    g.add_argument("--check", nargs="*", metavar="FILE", help="changed files; the listed ones are checked")
    try:
        a = p.parse_args(argv)
    except SystemExit as e:
        return e.code if isinstance(e.code, int) else 2
    return install(say=say) if a.install else check(a.check, say=say)


if __name__ == "__main__":
    sys.exit(main())
