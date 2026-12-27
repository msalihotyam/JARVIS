"""Pre-queue checker for slice specs (SPECGUARD2).

Reads only structured data: the owned-files list, one machine line
"DOKUNULAN KORUMALAR: a, b" (or "...: yok") and one optional "TOKEN: a, b"
line. Spec prose is never parsed. Guard tables are read from main's code and
tests under `root`. Fail-closed: anything it cannot read or decide refuses.

    python scripts/spec_guard.py PROMPT.md --owned "a,b (new)" [--root DIR]

prints OK or one reason per line; exit 0 ok, 1 refused, 2 bad input.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import fnmatch
import os
import re
import subprocess  # nosec B404 - local `git ls-files` only, fixed argv, no shell
import sys
import threading
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard_tests  # noqa: E402 - SPECGUARD3: the one guard-test table and its scan

MAX_PROMPT = 1024 * 1024
MAX_GUARD = 4 * 1024 * 1024
MAX_LS = 64 * 1024 * 1024
LS_TIMEOUT = 60.0  # seconds for `git ls-files` to finish; past it the process is killed and the check refuses
# K62: a "(new)" owned entry is a file with one of these extensions; anything else is refused (one place)
NEW_EXTENSIONS = (".py", ".qml", ".json", ".md", ".txt", ".ps1", ".toml", ".csv", ".svg", ".png")
# READERKEY2: no child gets a JARVIS_* name with such an end; a copy of conveyor.SECRET_ENDS (conveyor imports this file)
SECRET_ENDS = ("KEY", "TOKEN", "SECRET", "PASSWORD")
# PK4SEC1: all that the child git may see, in any key case: how to run, and where its own config is
GIT_ENV = frozenset({"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
                     "HOME", "HOMEDRIVE", "HOMEPATH", "USERPROFILE", "XDG_CONFIG_HOME"})
MAX_PATH = 200
MAX_OWNED = 200
MAX_NAMES = 64

DECLARE = "DOKUNULAN KORUMALAR:"
TOKEN = "TOKEN:"
BAD_INPUT = ("bad_spec", "too_large", "bad_owned", "bad_root")

# Guarded module names are built, never written whole (their own guards scan for them).
_BF = "brain_" + "fs"
_TC = "talk_" + "card"
_TR = "talk_" + "redact"
_TH = "talk_" + "home"
_BT = "brain_" + "tools"
_BR = "brain_" + "runtime"
_TG = "telegram_" + "client"

FACE_PORT_TEST = "tests/test_face_port.py"
TALK_HOME_TEST = "tests/test_" + _TH + ".py"
TOKENS_PY = "jarvis/face/tokens.py"
_IMPORTERS = ("jarvis/**/*.py",)

# DICTIONARY v1: name -> (the guard's test files, owned-path globs it covers).
# Rows with no glob are code-read (face_shell.allow, face_port.exempt,
# talk_home.consumers, backlog.crlf) or declare-only (protected_paths).
DICT: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "face_shell.allow": (("tests/test_face_shell.py",), ()),
    "face_shell.imports": (("tests/test_face_shell.py",), ("jarvis/face/**/*.py",)),
    "face_port.exempt": ((FACE_PORT_TEST,), ()),
    "port.commands": ((FACE_PORT_TEST,), ("jarvis/face/port.py",)),
    "net_server.remote": (("tests/test_face_net_server.py",), ("jarvis/face/net_server.py",)),
    "net_server.routes": (("tests/test_face_net_server.py",), ("jarvis/face/net_server.py",)),
    "wire.contract": (("tests/test_face_wire.py",), ("jarvis/face/wire.py",)),
    "net_client.slots": (("tests/test_face_net_client.py",), ("jarvis/face/port.py",)),
    "tokens": (("tests/test_face_tokens.py",), (TOKENS_PY, "jarvis/face/qml/*.qml")),
    _TH + ".consumers": ((TALK_HOME_TEST,), ()),
    _TR + ".importers": (("tests/test_" + _TR + ".py",), _IMPORTERS),
    _BF + ".users": (("tests/test_" + _BF + ".py",), _IMPORTERS),
    _BT + ".static": (("tests/test_" + _BT + ".py",), ("jarvis/" + _BT + ".py", "jarvis/brain_*.py")),
    _BR + ".static": (("tests/test_" + _BR + ".py",), ("jarvis/" + _BR + ".py",)),
    "telegram.nowhere": (("tests/test_" + _TG + ".py", "tests/test_talk_tg_media_work.py"),
                         ("jarvis/talk_tg*.py", "jarvis/telegram_*.py")),
    _TC + ".name": (("tests/test_" + _TC + ".py",), _IMPORTERS),
    "conveyor.protected": (("tests/test_conveyor.py",), ("scripts/conveyor.py",)),
    "backlog.crlf": (("tests/test_conveyor.py",), ()),
    # SPECGUARD4: no repo test pins the real shards (the loader/precheck tests use temp folders), so declare-only
    "durations": ((), ("scripts/test_durations.d/*.json",)),
    "protected_paths": ((), ()),
    "conv_request.importers": (("tests/test_conv_request.py",), _IMPORTERS),
    "engine_proc.importers": (("tests/test_engine_proc.py",), _IMPORTERS),
    "outbox.importers": (("tests/test_face_outbox.py",), _IMPORTERS),
}

_SAFE = re.compile(r"[A-Za-z0-9._/-]+")
_RESERVED = re.compile(r"(?i)(con|prn|aux|nul|com\d|lpt\d)(\..*)?")
_NAME = re.compile(r"[a-z][a-z0-9_.]*")
_TOKEN_NAME = re.compile(r"([a-z][a-z0-9_]*)\.([a-z0-9_]+)")


class Verdict(NamedTuple):
    ok: bool
    reasons: tuple[str, ...]


class _Bad(Exception):
    pass


def _q(text: object) -> str:
    return ascii(text)[:80]


def _glob(path: str, pattern: str) -> bool:
    """Segment glob, case-folded; '**' spans zero or more segments."""
    p, g = path.casefold().split("/"), pattern.split("/")

    def m(i: int, j: int) -> bool:
        if j == len(g):
            return i == len(p)
        if g[j] == "**":
            return any(m(k, j + 1) for k in range(i, len(p) + 1))
        return i < len(p) and fnmatch.fnmatchcase(p[i], g[j]) and m(i + 1, j + 1)

    return m(0, 0)


def _protected(path: str) -> bool:
    segs = path.casefold().split("/")
    base = segs[-1]
    return segs[0] == "data" or ".jarvis" in segs or base.startswith(".env") or base == "uv.lock"


def _parse(src: str) -> ast.AST | None:
    try:
        return ast.parse(src)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return None


def _targets(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.Assign):
        return list(node.targets)
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return [node.target]
    return []


def _path_of(node: ast.AST) -> str | None:
    """A repo path from "a/b", ("a", "b") or ROOT / "a" / "b"."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, (ast.Tuple, ast.List)) and node.elts and all(
            isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
        return "/".join(e.value for e in node.elts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        left = "" if isinstance(node.left, ast.Name) else _path_of(node.left)
        right = _path_of(node.right)
        if left is None or right is None:
            return None
        return left + "/" + right if left else right
    return None


def _th_users(src: str) -> set[str] | None:
    """The literal list compared with _users(REPO / "jarvis"); one ast walk (linear, comments unseen).

    Zero matches, an empty or non-literal list, or two different lists -> None (reader failed)."""
    tree = _parse(src)
    if tree is None:
        return None
    found: set[frozenset[str]] = set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Call) or len(n.args) < 2:
            continue
        call, table = n.args[0], n.args[1]
        if not (isinstance(call, ast.Call) and len(call.args) == 1
                and getattr(call.func, "attr", getattr(call.func, "id", None)) == "_users"
                and _path_of(call.args[0]) == "jarvis" and isinstance(table, (ast.List, ast.Tuple))):
            continue
        if not table.elts or not all(isinstance(e, ast.Constant) and isinstance(e.value, str) for e in table.elts):
            return None
        found.add(frozenset(e.value for e in table.elts))
    return set(next(iter(found))) if len(found) == 1 else None


def _port_exempt(src: str) -> tuple[set[str]] | None:
    """(exempt paths,) from any *EXEMPT* assignment; the guard must import the port or list exemptions."""
    tree = _parse(src)
    if tree is None:
        return None
    exempt, imports = set(), False
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and (n.module == "jarvis.face.port" or (
                n.module == "jarvis.face" and any(a.name == "port" for a in n.names))):
            imports = True
        elif isinstance(n, ast.Import) and any(a.name == "jarvis.face.port" for a in n.names):
            imports = True
        elif any(isinstance(t, ast.Name) and "EXEMPT" in t.id for t in _targets(n)):
            value = n.value
            if isinstance(value, ast.Call) and len(value.args) == 1:
                value = value.args[0]
            for e in value.elts if isinstance(value, (ast.Set, ast.List, ast.Tuple)) else [value]:
                p = _path_of(e)
                if p is None:
                    return None
                exempt.add(p)
    return (exempt,) if exempt or imports else None


def _render(node: ast.AST, name: str, value: object) -> str | None:
    if isinstance(node, ast.Constant):
        return str(node.value)
    if isinstance(node, ast.Name) and node.id == name:
        return str(value)
    if isinstance(node, ast.FormattedValue):
        return _render(node.value, name, value)
    if isinstance(node, ast.JoinedStr):
        parts = [_render(p, name, value) for p in node.values]
        return None if None in parts else "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _render(node.left, name, value), _render(node.right, name, value)
        return None if left is None or right is None else left + right
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "str" and len(node.args) == 1:
        return _render(node.args[0], name, value)
    return None


def _unwrap(node: ast.AST | None, top: dict[str, ast.AST]) -> ast.AST | None:
    for _ in range(4):
        if isinstance(node, ast.Call) and len(node.args) == 1:
            node = node.args[0]
        elif isinstance(node, ast.Name) and node.id in top:
            node = top[node.id]
        else:
            break
    return node


def _keys(node: ast.AST | None) -> set[str] | None:
    """Literal string keys; None for **unpacking, non-constant keys or a filtered comprehension."""
    keys: set[str | None] = set()
    if isinstance(node, ast.Dict):
        for k in node.keys:
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                return None
            keys.add(k.value)
    elif isinstance(node, ast.DictComp) and len(node.generators) == 1:
        gen = node.generators[0]
        if gen.ifs or not (isinstance(gen.target, ast.Name) and isinstance(gen.iter, (ast.Tuple, ast.List))):
            return None
        values = [ast.literal_eval(e) for e in gen.iter.elts]
        keys = {_render(node.key, gen.target.id, v) for v in values}
        if None in keys:
            return None
    return keys or None


def _token_groups(src: str) -> dict[str, set[str]]:
    """group -> keys of main's TOKENS table; {} when it cannot be read."""
    tree = _parse(src)
    if tree is None:
        return {}
    top: dict[str, ast.AST] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            top[node.targets[0].id] = node.value
    table = _unwrap(top.get("TOKENS"), top)
    if not isinstance(table, ast.Dict):
        return {}
    groups = {}
    try:
        for k, v in zip(table.keys, table.values):
            if not (isinstance(k, ast.Constant) and isinstance(k.value, str)):
                return {}  # F12: a ** unpack (key None) or computed key: refuse the whole table
            keys = _keys(_unwrap(v, top))
            if keys is None:
                return {}
            groups[k.value] = keys
    except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError):
        return {}
    return groups


def _token_known(groups: dict[str, set[str]], group: str, key: str) -> bool:
    keys = groups.get(group, set())
    if group == "space":
        bare = key[len("space_"):] if key.startswith("space_") else key
        return bare in keys or "space_" + bare in keys
    return key in keys


def _imports(tree: ast.AST, rel: str) -> set[str]:
    """Dotted names a module imports (each 'from a import b' also gives 'a.b')."""
    pkg = rel[:-3].split("/")[:-1]
    found: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            found |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            base = n.module or ""
            if n.level:
                up = pkg[:len(pkg) - (n.level - 1)] if n.level - 1 <= len(pkg) else []
                base = ".".join(up + ([base] if base else []))
            found.add(base)
            found |= {base + "." + a.name for a in n.names}
    return found


def _owned_entry(entry: object) -> tuple[str, bool] | None:
    if not isinstance(entry, str) or "\x00" in entry:
        raise _Bad
    text = entry.strip()
    new = text.endswith("(new)")
    if new:
        text = text[:-5].strip()
    if not text:
        if new:  # F5: a bare "(new)" names no file; refuse, never drop
            raise _Bad
        return None
    if len(text) > MAX_PATH:
        raise _Bad
    path = text.replace("\\", "/")
    slash = path.endswith("/")
    if slash:
        path = path[:-1]
    if not _SAFE.fullmatch(path):
        raise _Bad
    for seg in path.split("/"):
        if seg in ("", ".", "..") or seg.endswith(".") or _RESERVED.fullmatch(seg):
            raise _Bad
    return path + "/" * slash, new  # the trailing "/" marks a directory spelling for owned_directory


def _root(root: object) -> Path | None:
    try:
        text = os.fspath(root)
        if not isinstance(text, str) or not text or "\x00" in text or text[:2] in ("\\\\", "//"):
            return None
        path = Path(text).resolve()
        return path if path.is_dir() else None
    except (TypeError, ValueError, OSError, RuntimeError):
        return None


def _inside(root: Path, rel: str) -> Path | None:
    try:
        path = (root / rel).resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None
    return path if path.is_relative_to(root) else None


def _read(root: Path, rel: str) -> str | None:
    path = _inside(root, rel)
    try:
        if path is None or not path.is_file():
            return None
        with path.open("rb") as fh:
            data = fh.read(MAX_GUARD + 1)
        if len(data) > MAX_GUARD:
            return None
        return data.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _tracked(root: Path) -> set[str] | None:
    """Casefolded paths `git ls-files` lists under root (main's index, not the working tree); None on any failure."""
    env = {k: v for k, v in os.environ.items() if k.upper() in GIT_ENV and not k.startswith("GIT_")
           and not (k.upper().startswith("JARVIS_") and k.upper().endswith(SECRET_ENDS))}
    argv = ["git", "-c", "core.fsmonitor=false", "-C", str(root), "ls-files", "-z"]
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,  # nosec B603 B607
                                stderr=subprocess.DEVNULL, env=env)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    out: list[bytes] = []

    def pump() -> None:
        with contextlib.suppress(OSError, ValueError):
            out.append(proc.stdout.read(MAX_LS + 1))

    # F11: the capped read runs on a daemon thread so a git that never exits is cut at LS_TIMEOUT
    reader = threading.Thread(target=pump, name="spec_guard-ls-files", daemon=True)
    try:
        reader.start()
        reader.join(LS_TIMEOUT)
        if reader.is_alive() or not out or len(out[0]) > MAX_LS or proc.wait(timeout=LS_TIMEOUT) != 0:
            return None
        return {p.casefold() for p in out[0].decode("utf-8").split("\0") if p}
    except (OSError, ValueError, UnicodeDecodeError, RuntimeError, subprocess.SubprocessError):
        return None
    finally:
        if proc.poll() is None:
            with contextlib.suppress(OSError):
                proc.kill()
        with contextlib.suppress(subprocess.SubprocessError):
            proc.wait(timeout=LS_TIMEOUT)  # reap; bounded even if the kill did not land
        if not reader.is_alive():
            proc.stdout.close()


def _owned_shape(owned: list[tuple[str, bool]], root: Path, reasons: list[str]) -> None:
    """K62: an existing entry is an exact tracked file; a "(new)" one is a listed-extension file under folders."""
    if not owned:
        return
    files = _tracked(root)
    if files is None:
        reasons.append("reader_failed: git ls-files")
        return
    dirs = {f.rsplit("/", i)[0] for f in files for i in range(1, f.count("/") + 1)}
    for p, new in owned:
        path = p.rstrip("/")
        key = path.casefold()
        if key in dirs:
            reasons.append("owned_directory: " + path)
        if not new:
            if key not in files:
                reasons.append("owned_missing: " + path)
            continue
        if Path(key).suffix not in NEW_EXTENSIONS:
            reasons.append("owned_extension: " + path)
        if key in files:
            reasons.append("owned_new_exists: " + path)
        parts = path.split("/")
        for i in range(1, len(parts)):  # every parent: never a tracked file, never a non-folder on disk
            parent = "/".join(parts[:i])
            if parent.casefold() in files or (os.path.lexists(root / parent) and not os.path.isdir(root / parent)):
                reasons.append("owned_parent: " + path)
                break


def _machine_line(lines: list[str], head: str) -> list[str]:
    return [line[len(head):] for line in lines if line.startswith(head)]


def _items(body: str) -> list[str]:
    return [x.strip() for x in body.split(",")]


def _declared(lines: list[str], reasons: list[str]) -> set[str] | None:
    found = _machine_line(lines, DECLARE)
    if not found:
        reasons.append("no_declaration")
        return None
    if len(found) > 1:
        reasons.append("two_declarations")
        return None
    items = _items(found[0])
    if items == ["yok"]:
        return set()
    if "yok" in items:
        reasons.append("yok_with_names")
        return None
    if len(items) > MAX_NAMES or "" in items:
        reasons.append("bad_declaration")
        return None
    bad = [x for x in items if not _NAME.fullmatch(x) or x not in DICT]
    reasons.extend("unknown_guard: " + _q(x) for x in bad)
    return None if bad else set(items)


def _tokens(lines: list[str], reasons: list[str]) -> list[tuple[str, str]]:
    found = _machine_line(lines, TOKEN)
    if not found:
        return []
    if len(found) > 1:
        reasons.append("two_token_lines")
        return []
    items = _items(found[0])
    if len(items) > MAX_NAMES:
        reasons.append("bad_token: too many")
        return []
    out = []
    for x in items:
        m = _TOKEN_NAME.fullmatch(x)
        if m is None:
            reasons.append("bad_token: " + _q(x))
        else:
            out.append((m.group(1), m.group(2)))
    return out


def _required(owned: list[tuple[str, bool]], root: Path, reasons: list[str]) -> set[str]:
    req: set[str] = set()
    for p, new in owned:
        req |= {name for name, (_, globs) in DICT.items() if any(_glob(p, g) for g in globs)}
        if new and _glob(p, "jarvis/face/*.py"):
            req.add("face_shell.allow")
        if p.casefold() == "build/conveyor/backlog.json":
            req.add("backlog.crlf")

    exempt: set[str] = set()
    if any(_glob(p, "jarvis/face/**") for p, _ in owned):
        src = _read(root, FACE_PORT_TEST)
        table = _port_exempt(src) if src is not None else None
        if table is None:
            reasons.append("reader_failed: " + FACE_PORT_TEST)
        else:
            exempt = {e.casefold() for e in table[0]}
    users: set[str] = set()
    if any(_glob(p, "jarvis/**") for p, _ in owned):
        src = _read(root, TALK_HOME_TEST)
        table = _th_users(src) if src is not None else None
        if table is None:
            reasons.append("reader_failed: " + TALK_HOME_TEST)
        else:
            users = {u.casefold() for u in table}

    for p, new in owned:
        key = p.casefold()
        if key in exempt:
            req.add("face_port.exempt")
        if _glob(p, "jarvis/*.py") and key.split("/")[-1] in users:
            req.add(_TH + ".consumers")
        # F7: a protected path is refused by _check and never opened here
        if new or _protected(p) or not key.endswith(".py") or key.startswith("tests/") or _inside(root, p) is None:
            continue
        src = _read(root, p)
        tree = _parse(src) if src is not None else None
        if tree is None:
            reasons.append("reader_failed: " + p)
            continue
        imports = _imports(tree, key)
        if _glob(p, "jarvis/face/**/*.py") and key != "jarvis/face/port.py" and "jarvis.face.port" in imports:
            req.add("face_port.exempt")
        if _glob(p, "jarvis/**/*.py") and "jarvis." + _TH in imports:
            req.add(_TH + ".consumers")
        if "backlog.json" in src:
            req.add("backlog.crlf")
    return req


def _check(spec_text: object, owned_in: object, root_in: object) -> list[str]:
    if not isinstance(spec_text, str):
        return ["bad_spec"]
    if len(spec_text) > MAX_PROMPT:
        return ["too_large"]
    try:
        size = len(spec_text.encode("utf-8"))
    except UnicodeEncodeError:
        return ["bad_spec"]
    if size > MAX_PROMPT:
        return ["too_large"]
    if not isinstance(owned_in, (list, tuple)) or len(owned_in) > MAX_OWNED:
        return ["bad_owned"]
    try:
        owned = [e for e in (_owned_entry(x) for x in owned_in) if e is not None]
    except _Bad:
        return ["bad_owned"]
    root = _root(root_in)
    if root is None:
        return ["bad_root"]

    reasons: list[str] = []
    # specs own files only: a directory matches no file glob and skips the code read (fail-open), so refuse it
    reasons.extend("owned_directory: " + p.rstrip("/") for p, _ in owned if p.endswith("/") or os.path.isdir(root / p))
    _owned_shape(owned, root, reasons)
    # a symlink or junction alias names a guarded file by an unguarded path (F2 probe), so refuse any link on the way
    for p, _ in owned:
        lexical = root / p.rstrip("/")
        try:
            aliased = os.path.normcase(lexical.resolve()) != os.path.normcase(lexical)
        except (OSError, RuntimeError, ValueError):
            aliased = True
        if aliased:
            reasons.append("owned_link: " + p.rstrip("/"))
    lines = spec_text.splitlines()
    declared = _declared(lines, reasons)
    tokens = _tokens(lines, reasons)
    owned_keys = {p.casefold() for p, _ in owned}

    reasons.extend("protected_path: " + p for p, _ in owned if _protected(p))
    required = _required(owned, root, reasons)
    if declared is not None:  # (i) and (ii)
        reasons.extend("guard_missing: " + n for n in sorted(required - declared - {"protected_paths"}))
        reasons.extend("guard_extra: " + n for n in sorted(declared - required - {"protected_paths"}))
        for name in sorted(declared):
            reasons.extend("guard_file_not_owned: " + f for f in DICT[name][0] if f not in owned_keys)
    # (iii)
    reasons.extend("owned_missing: " + p for p, new in owned if not new and _inside(root, p) is None)
    # a "(new)" path that already exists skips the code-read guards above: refuse it (lexists: links too)
    reasons.extend("owned_new_exists: " + p for p, new in owned if new and os.path.lexists(root / p))
    # (iv)
    if tokens and TOKENS_PY not in owned_keys:
        src = _read(root, TOKENS_PY)
        groups = _token_groups(src) if src is not None else {}
        if not groups:
            reasons.append("reader_failed: " + TOKENS_PY)
        else:
            reasons.extend("unknown_token: " + g + "." + k for g, k in tokens if not _token_known(groups, g, k))
    return list(dict.fromkeys(reasons))


def check(spec_text: str, owned: list[str], root: Path) -> Verdict:
    """Never raises: any failure is a refusal."""
    try:
        reasons = _check(spec_text, owned, root)
    except Exception:  # fail closed on anything unforeseen
        reasons = ["internal_error"]
    return Verdict(not reasons, tuple(reasons))


def _emit(lines: list[str]) -> bool:
    try:
        out = sys.stdout
        enc = getattr(out, "encoding", None) or "utf-8"
        for line in lines:
            out.write(line.encode(enc, "backslashreplace").decode(enc) + "\n")
        out.flush()
        return True
    except (OSError, ValueError, LookupError, AttributeError, UnicodeError):
        return False


def discover(spec_text, owned, changes=None):
    """SPECGUARD3 preflight: (text, None) with every guard test the change reaches added to the
    Run: line, or (None, reason). changes: {path: (before, after)} of the stack under the slice.
    It may only add tests or refuse, never drop one."""
    if not isinstance(spec_text, str) or not isinstance(owned, (list, tuple)) \
            or not all(isinstance(p, str) for p in owned):
        return None, "guard: spec text and owned files must be text"
    own = {p.replace("\\", "/") for p in owned}
    hits, pinned, why = guard_tests.scan({} if changes is None else changes, own)
    if why:
        return None, why
    for mod in pinned:
        if guard_tests.test_path(mod) not in own:
            return None, guard_tests.refusal(mod)
    if not hits:
        return spec_text, None
    text = guard_tests.rewrite_run(spec_text, hits)
    if text is None:
        return None, f"guard {hits[0]}: no Run: line to add it to"
    return text, None


def main(argv: list[str] | None = None) -> int:
    try:
        parser = argparse.ArgumentParser(prog="spec_guard", description="Check a slice spec's guard declaration.")
        parser.add_argument("prompt")
        parser.add_argument("--owned", required=True, help='comma list, e.g. "a.py,b.py (new)"')
        parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
        try:
            args = parser.parse_args(argv)
        except SystemExit:
            return 2
        try:
            with open(args.prompt, "rb") as fh:
                data = fh.read(MAX_PROMPT + 1)
        except (OSError, ValueError):
            _emit(["bad_spec"])
            return 2
        if len(data) > MAX_PROMPT:
            _emit(["too_large"])
            return 2
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            _emit(["bad_spec"])
            return 2
        verdict = check(text, args.owned.split(","), Path(args.root))
        if not _emit(list(verdict.reasons) or ["OK"]):
            return 2
        if verdict.ok:
            return 0
        return 2 if any(r in BAD_INPUT for r in verdict.reasons) else 1
    except Exception:  # never raise out of the CLI
        return 2


if __name__ == "__main__":
    sys.exit(main())
