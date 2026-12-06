"""Build build/stt_venv or build/tts_venv from a hash-pinned lock file.

Manual tool, run by hand on the Predator. pip reaches the network only
during the install step, and only for the exact wheels the lock pins by hash.
Nothing under jarvis/ imports this module; the service uses the finished venv
through engine_proc.

Usage: python dev/engines/setup_venv.py --engine stt|tts --lock <path> [--replace]
Exit codes: 0 done, 1 refused, 2 usage.
"""

import os
import re
import shutil
import stat
import subprocess  # nosec B404 - argv lists only, shell=False
import sys
from dataclasses import dataclass
from pathlib import Path

ENGINES = ("stt", "tts")
MAX_LOCK_BYTES = 1 << 20
PIP_FLAGS = ("--require-hashes", "--only-binary=:all:", "--no-deps")
PASSED = "passed"
SKIPPED = "skipped: worker missing"
VERIFY_TIMEOUT = 120
_NAME = re.compile(r"[a-z0-9_]+\Z")
_REQ = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,-]+\])?==[A-Za-z0-9.+!_-]+\Z")
_HASH = re.compile(r"--hash=sha256:[0-9a-f]{64}\Z")
_DEVICE = re.compile(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[0-9¹²³]|LPT[0-9¹²³])(\..*)?\Z", re.I)
# Loads the worker from its file path inside the venv (-I: no repo, no cwd, no PYTHON* env).
_VERIFY = (
    "import importlib.util,sys\n"
    "s=importlib.util.spec_from_file_location('engine_worker',sys.argv[1])\n"
    "m=importlib.util.module_from_spec(s)\n"
    "try:\n"
    " s.loader.exec_module(m)\n"
    "except SystemExit:\n"
    " sys.exit(4)\n"
    "t=getattr(m,'ADAPTERS',None)\n"
    "ok=isinstance(t,dict) and bool(t) and all(callable(f) for f in t.values())\n"
    "sys.exit(0 if ok else 3)\n"
)


@dataclass(frozen=True)
class Refused:
    reason: str


def run(argv, timeout=None):
    """Default runner: argv list, no shell, no stdin; returns the exit code (-1 on failure)."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, timeout=timeout, check=False)  # nosec B603
    except (OSError, ValueError, subprocess.SubprocessError):
        return -1
    return done.returncode


def path_refusal(text, what):
    """Lexical check before any filesystem call: no UNC/device/stream/drive-relative path."""
    if not isinstance(text, str) or not text:
        return Refused(f"{what} path is empty")
    if any(ord(c) < 32 or ord(c) == 127 or 0x80 <= ord(c) < 0xA0 for c in text):
        return Refused(f"{what} path has a control character")
    if text[:2] in ("\\\\", "//", "\\/", "/\\"):
        return Refused(f"{what} path is a network or device path")
    if ":" in text[2:] or (text[1:2] == ":" and text[2:3] not in ("\\", "/")):
        return Refused(f"{what} path has a stream or drive-relative part")
    if any(_DEVICE.match(part.rstrip(" .")) for part in re.split(r"[\\/]", text)):
        return Refused(f"{what} path names a device")
    return None


def parse_lock(data):
    """Validate lock bytes; returns the pinned requirement list or Refused."""
    if not isinstance(data, bytes):
        return Refused("lock is not bytes")
    if len(data) > MAX_LOCK_BYTES:
        return Refused("lock is too large")
    if not data.isascii():
        return Refused("lock is not ascii")
    text = data.decode("ascii").replace("\r\n", "\n")
    if any((ord(c) < 32 and c not in "\t\n") or ord(c) == 127 for c in text):
        return Refused("lock has a control character")
    reqs, buf, start = [], [], 0
    for no, line in enumerate(text.split("\n"), 1):
        s = line.strip()
        if not buf:
            start = no
            if not s or s.startswith("#"):
                continue
        more = s.endswith("\\")
        buf.append(s[:-1] if more else s)
        if more:
            continue
        tokens, buf = " ".join(buf).split(), []
        if not tokens or not _REQ.match(tokens[0]):
            return Refused(f"line {start}: not a name==version requirement")
        if len(tokens) == 1:
            return Refused(f"line {start}: requirement has no --hash")
        if not all(_HASH.match(t) for t in tokens[1:]):
            return Refused(f"line {start}: only --hash=sha256:<hex> may follow a requirement")
        reqs.append(tokens[0])
    if buf:
        return Refused(f"line {start}: dangling continuation")
    if not reqs:
        return Refused("lock has no requirements")
    return reqs


def read_lock(path):
    """Read and validate the lock file; returns its bytes or Refused."""
    bad = path_refusal(path, "lock")
    if bad:
        return bad
    try:
        st = os.lstat(path)
    except OSError:
        return Refused("lock file missing")
    if not stat.S_ISREG(st.st_mode):
        return Refused("lock is not a regular file")
    if st.st_size > MAX_LOCK_BYTES:
        return Refused("lock is too large")
    try:
        with open(path, "rb") as fh:
            data = fh.read(MAX_LOCK_BYTES + 1)
    except OSError:
        return Refused("lock file unreadable")
    bad = parse_lock(data)
    return bad if isinstance(bad, Refused) else data


def target_path(repo, engine, target=None):
    """The venv folder: a direct, non-link child of <repo>/build with a [a-z0-9_] name."""
    if engine not in ENGINES:
        return Refused("engine must be stt or tts")
    build = os.path.join(os.path.abspath(str(repo)), "build")
    text = os.path.join(build, f"{engine}_venv") if target is None else str(target)
    bad = path_refusal(text, "target")
    if bad:
        return bad
    if os.path.normpath(text) != text or not os.path.isabs(text):
        return Refused("target is not a normal absolute path")
    parent, name = os.path.split(text)
    if os.path.normcase(parent) != os.path.normcase(build) or not _NAME.match(name):
        return Refused("target must be a direct child of build/")
    for p in (build, text):
        if os.path.islink(p) or os.path.isjunction(p):
            return Refused("target or build/ is a link")
    return Path(text)


def venv_python(venv):
    venv = Path(venv)
    return venv / "Scripts" / "python.exe" if sys.platform == "win32" else venv / "bin" / "python"


def _call(runner, argv, timeout=None):
    try:
        rc = runner(argv, timeout=timeout)
    except Exception:  # an injected runner must not make a public function raise
        return -1
    return rc if isinstance(rc, int) and not isinstance(rc, bool) else -1


def verify(engine, python, *, repo, runner=run):
    """Offline check: the venv python loads the worker's ADAPTERS table from its file path."""
    worker = Path(str(repo)) / "dev" / "engines" / f"{engine}_worker.py"
    try:
        st = os.lstat(worker)
    except FileNotFoundError:
        return SKIPPED
    except OSError:
        return Refused("worker unreadable")
    if not stat.S_ISREG(st.st_mode):
        return Refused("worker is not a regular file")
    if _call(runner, [str(python), "-I", "-c", _VERIFY, str(worker)], VERIFY_TIMEOUT) != 0:
        return Refused("worker check failed in the venv")
    return PASSED


def _undo(dest, reason):
    shutil.rmtree(dest, ignore_errors=True)  # a half-built venv must not look usable to engine_proc
    return Refused(reason)


def setup(engine, lock, *, repo, replace=False, runner=run, target=None):
    """Create the venv from the lock; returns PASSED, SKIPPED or Refused. Never raises."""
    try:
        data = read_lock(lock)
        if isinstance(data, Refused):
            return data
        dest = target_path(repo, engine, target)
        if isinstance(dest, Refused):
            return dest
        if os.path.lexists(dest):
            if not replace:
                return Refused("target exists; pass --replace to rebuild it")
            shutil.rmtree(dest)
        if _call(runner, [sys.executable, "-m", "venv", str(dest)]) != 0:
            return _undo(dest, "venv creation failed")
        py = venv_python(dest)
        if not py.is_file():
            return _undo(dest, "venv python missing")
        lock_copy = dest / "requirements.lock"
        lock_copy.write_bytes(data)  # install from the validated bytes, not the caller's file
        argv = [str(py), "-m", "pip", "install", *PIP_FLAGS, "-r", str(lock_copy)]
        if _call(runner, argv) != 0:
            return _undo(dest, "pip install failed")
        result = verify(engine, py, repo=repo, runner=runner)
        return _undo(dest, result.reason) if isinstance(result, Refused) else result
    except (OSError, ValueError):
        return Refused("filesystem step failed")


def parse_args(argv):
    """Strict argv: --engine stt|tts, --lock <path>, --replace, each at most once."""
    try:
        tokens = list(argv)
    except TypeError:
        return Refused("argv is not a list")
    out, i = {}, 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--replace" and "replace" not in out:
            out["replace"], i = True, i + 1
            continue
        if tok in ("--engine", "--lock") and tok[2:] not in out and i + 1 < len(tokens):
            value = tokens[i + 1]
            if isinstance(value, str) and value and not value.startswith("-"):
                out[tok[2:]], i = value, i + 2
                continue
        return Refused(f"unexpected argument at position {i + 1}")
    if out.get("engine") not in ENGINES:
        return Refused("--engine stt|tts is required")
    if "lock" not in out:
        return Refused("--lock <path> is required")
    out.setdefault("replace", False)
    return out


def main(argv=None, *, runner=run, repo=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if isinstance(args, Refused):
        print(f"usage: setup_venv.py --engine stt|tts --lock <path> [--replace] ({args.reason})", file=sys.stderr)
        return 2
    repo = Path(__file__).resolve().parents[2] if repo is None else repo
    result = setup(args["engine"], args["lock"], repo=repo, replace=args["replace"], runner=runner)
    if isinstance(result, Refused):
        print(f"refused: {result.reason}", file=sys.stderr)
        return 1
    print(result)
    return 0


if __name__ == "__main__":
    sys.exit(main())
