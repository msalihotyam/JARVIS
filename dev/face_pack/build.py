"""FACEPACK1: build the small package copied to the Nitro.

Only the window's client modules, QML, fonts and icon enter; never the repo, never
data. Deterministic: same inputs give a byte-identical zip. Development tool:
no product code imports it; no child process, no network, no environment
reads; git is never called (the commit is taken as text).

Non-goal: detecting deliberately hidden dynamic imports. The closure check is a build-correctness aid; confidentiality rests on the allow-list and the hard exclusions.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import hashlib
import io
import json
import os
import re
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path

CLIENT_MODULES = (
    "shell", "view", "port", "pane_values", "wire", "net_client", "keystore", "connect", "geometry",
    "tokens", "composer", "md_blocks", "mic", "hotkey", "talk_flow", "pair_form", "timefmt",
    "status_word", "board_view", "remaining", "topics_view", "card_view",
    "notice_view", "pair_show", "dict_bind", "draft_insert", "mic_qt", "hotkey_bind", "hotkey_msg",
    "draft_split", "speak_player", "speak_out_qt", "conv_receipts", "shot_attach",
    "dictate3", "ui_gc", "appid", "tray", "svg_check", "svg_paint", "tg_render", "checked_open",
)
# FACEPACK3: beside the face folder, for the file buttons of the chat: read and save, "Aç", the name rule of both
TOP_MODULES = ("output_file", "open_output", "out_name")
ASSETS = ("jarvis/ui/qml/assets/app.ico",)  # the picture of the window, the taskbar and the tray
TREES = ("jarvis/face/qml", "jarvis/face/fonts")
STUBS = ("jarvis/__init__.py", "jarvis/face/__init__.py")
SIZE_CAP = 30 * 1024 * 1024
EXCLUDED_DIRS = frozenset({"data", "talk", "build", "tests", ".git", ".claude"})
EXCLUDED_NAMES = (".env*", "*.db", "*.key", "*.pem", "*.sqlite*")
RESERVED = frozenset({"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
                     | {f"{p}{n}" for p in ("COM", "LPT") for n in (*"123456789", "¹", "²", "³")})
COMMIT_RE = re.compile(r"[0-9a-f]{40}")
ZIP_DATE = (1980, 1, 1, 0, 0, 0)
REPO = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Refusal:
    reason: str


@dataclass(frozen=True)
class Plan:
    root: Path
    commit: str
    files: tuple  # ((repo path, bytes), ...) sorted by path
    missing: tuple
    optional: tuple


def _mod_path(name):
    return f"jarvis/face/{name}.py"


def _module_paths():
    return [*map(_mod_path, CLIENT_MODULES), *(f"jarvis/{name}.py" for name in TOP_MODULES)]


def _dotted(rel):
    return rel.removesuffix(".py").replace("/", ".")


def _is_link(path):
    return path.is_symlink() or path.is_junction()


def _inside(path, rel, root):
    """The file's real location must be exactly <root>/<rel>: no link, no escape."""
    real = path.resolve()
    try:
        got = real.relative_to(root).as_posix()
    except ValueError:
        return False
    return os.path.normcase(got) == os.path.normcase(rel)


def _excluded(rel):
    parts = [p.casefold() for p in rel.split("/")]
    if any(p in EXCLUDED_DIRS for p in parts[:-1]):
        return True
    return any(fnmatch.fnmatchcase(p, pat) for p in parts for pat in EXCLUDED_NAMES)


def _walk(root, rel, out):
    """Every file under <root>/<rel>; a link anywhere -> refusal text."""
    try:
        entries = sorted(os.scandir(root / rel), key=lambda e: e.name)
    except OSError as exc:
        return f"cannot list {rel}: {type(exc).__name__}"
    for entry in entries:
        child = f"{rel}/{entry.name}"
        path = Path(entry.path)
        if _is_link(path):
            return f"link refused: {child}"
        if entry.is_dir(follow_symlinks=False):
            problem = _walk(root, child, out)
            if problem:
                return problem
        elif entry.is_file(follow_symlinks=False):
            out.append(child)
        else:
            return f"not a regular file: {child}"
    return None


def _try_catches_import_error(node):
    for handler in node.handlers:
        kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
        if any(isinstance(k, ast.Name) and k.id == "ImportError" for k in kinds):
            return True
    return False


_FUNCS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
_TRIES = (ast.Try, ast.TryStar)
_DYNAMIC = ("__import__", "import_module")


def _is_importlib(module):
    return module == "importlib" or (module or "").startswith("importlib.")


def _dynamic_names(tree):
    """(names bound to importlib or a dynamic-import function, problem text).

    Scope-blind on purpose: any binding anywhere in the module counts.
    """
    names = set(_DYNAMIC)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if _is_importlib(alias.name):
                    names.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(node, ast.ImportFrom) and not node.level:
            for alias in node.names:
                if alias.name == "*" and (_is_importlib(node.module) or node.module == "builtins"):
                    return names, f"star import from {node.module}"
                if _is_importlib(node.module) or alias.name in _DYNAMIC:
                    names.add(alias.asname or alias.name)
    return names, None


_LOADERS = frozenset({"importlib", "pkgutil", "runpy"})


def _loader_use(tree):
    """Why a module is not packed: it imports a loader module or names __import__; else None."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and not node.level:
            mods = [node.module or ""]
        else:
            mods = []
        for mod in mods:
            if mod.split(".")[0] in _LOADERS:
                return f"imports {mod.split('.')[0]}, not packed"
        # Name, Attribute, alias, def/class, arg, keyword, except-as, match capture/rest, global/nonlocal
        if any(getattr(node, f, None) == "__import__" for f in ("id", "attr", "name", "asname", "arg", "rest")) or (
                isinstance(node, (ast.Global, ast.Nonlocal)) and "__import__" in node.names):
            return "uses the name __import__, not packed"
    return None


def _chain(func):
    """The callee's attribute chain nodes and its root Name (or None)."""
    nodes = []
    while isinstance(func, ast.Attribute):
        nodes.append(func)
        func = func.value
    if isinstance(func, ast.Name):
        nodes.append(func)
        return nodes, func
    return nodes, None


def _literal_args(call):
    return all(isinstance(a, ast.Constant) for a in call.args) and all(
        k.arg is not None and isinstance(k.value, ast.Constant) for k in call.keywords)


def _imports(tree, package):
    """Yield (target module, optional, problem) for every import in a module.

    Optional = inside a function AND inside the body of a try whose handler names
    ImportError. A module-level try never makes an import optional.
    """
    def step(node, in_func, guarded):
        yield from visit(node, in_func and guarded)
        if isinstance(node, _FUNCS):
            for child in ast.iter_child_nodes(node):
                yield from step(child, True, False)
        elif isinstance(node, _TRIES):
            guard = in_func and _try_catches_import_error(node)
            for child in node.body:
                yield from step(child, in_func, guard)
            for child in (*node.handlers, *node.orelse, *node.finalbody):
                yield from step(child, in_func, False)
        else:
            for child in ast.iter_child_nodes(node):
                yield from step(child, in_func, guarded)

    def visit(node, optional):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name, optional, None
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split(".")
                if node.level > len(base):
                    yield None, False, f"relative import beyond top level (level {node.level})"
                    return
                base = base[: len(base) - node.level + 1]
                base = ".".join(base + ([node.module] if node.module else []))
            else:
                base = node.module
            if base in ("jarvis", "jarvis.face"):
                for alias in node.names:
                    yield f"{base}.{alias.name}", optional, None
            else:
                yield base, optional, None
        elif isinstance(node, ast.Call):
            chain, _ = _chain(node.func)
            callee.update(map(id, chain))
            fn = node.func
            name = fn.id if isinstance(fn, ast.Name) else fn.attr if isinstance(fn, ast.Attribute) else None
            # any link counts: C.load(n) / self.load(n) where a class body bound load from importlib
            if {n.id if isinstance(n, ast.Name) else n.attr for n in chain} & dynamic:
                arg = node.args[0] if node.args else None
                if len(node.args) > 1 or node.keywords:
                    # __import__ fromlist/level, import_module package, spec_from_file_location path
                    yield None, False, f"dynamic {name}() with extra arguments"
                elif not (_literal_args(node) and isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                          and not arg.value.startswith(".")):
                    yield None, False, f"dynamic {name}() with a non-literal argument"
                elif _is_importlib(arg.value) or arg.value == "builtins":
                    yield None, False, f"dynamic {name}() of {arg.value}"
                else:
                    yield arg.value, optional, None
        elif isinstance(node, (ast.Name, ast.Attribute)) and id(node) not in callee:
            # a Call is visited before its func, so a callee chain is already marked here
            name = node.id if isinstance(node, ast.Name) else node.attr
            if name in dynamic:
                yield None, False, f"dynamic import name {name} used outside a call"
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and (
                node.value in dynamic or _is_importlib(node.value) or node.value == "builtins"):
            # also sys.modules['importlib'].reload(n), sys.modules['builtins'].__dict__[...]
            # globals()['__import__'], getattr(builtins, '__import__'), vars(m)['import_module']
            yield None, False, f"dynamic import name {node.value} as a string"

    dynamic, problem = _dynamic_names(tree)
    if problem:
        yield None, False, problem
        return
    callee = set()
    yield from step(tree, False, False)


def _allowed(target, included):
    if target in ("jarvis", "jarvis.face") or target in included:
        return True
    top = target.split(".")[0]
    return top == "PySide6" or (top != "jarvis" and top in sys.stdlib_module_names)


def _closure(sources, included):
    """Refusal text or the tuple of optional imports."""
    optional = []
    for rel, data in sources:
        try:
            tree = ast.parse(data.decode("utf-8"), filename=rel)
        except (SyntaxError, ValueError, UnicodeDecodeError, RecursionError, MemoryError) as exc:
            return f"{rel}: cannot parse ({type(exc).__name__})"
        for target, is_optional, problem in _imports(tree, _dotted(rel).rpartition(".")[0]):
            if problem:
                return f"{rel}: {problem}"
            if _allowed(target, included):
                continue
            if is_optional:
                optional.append(f"{rel}: {target}")
                continue
            return f"{rel}: import {target} is not allowed"
        loader = _loader_use(tree)
        if loader:
            return f"{rel}: {loader}"
    return tuple(sorted(set(optional)))


def _collect(root):
    """(repo paths, missing) or refusal text. Nothing outside the allow-list is looked at."""
    for rel in ("jarvis", "jarvis/face"):
        if _is_link(root / rel) or not (root / rel).is_dir():
            return f"not a plain directory: {rel}"
    rels, missing = [], []
    for rel in (*_module_paths(), *ASSETS):
        path = root / rel
        if _is_link(path):
            return f"link refused: {rel}"
        if not path.exists():
            missing.append(rel)
        elif not path.is_file():
            return f"not a regular file: {rel}"
        else:
            rels.append(rel)
    for rel in TREES:
        path = root / rel
        if _is_link(path):
            return f"link refused: {rel}"
        if not path.exists():
            missing.append(rel)
            continue
        if not path.is_dir():
            return f"not a directory: {rel}"
        problem = _walk(root, rel, rels)
        if problem:
            return problem
    return sorted(rels), sorted(missing)


def _plan(repo_root, commit):
    if not isinstance(commit, str) or not COMMIT_RE.fullmatch(commit):
        return Refusal("commit must be 40 lowercase hex characters")
    root = Path(repo_root).resolve()
    if not root.is_dir():
        return Refusal("repo root is not a directory")
    got = _collect(root)
    if isinstance(got, str):
        return Refusal(got)
    rels, missing = got
    modules = set(_module_paths())
    for rel in rels:
        if _excluded(rel):
            return Refusal(f"excluded path: {rel}")
        if rel not in modules and rel.casefold().endswith((".py", ".pyw", ".pyc", ".pyd")):
            return Refusal(f"python file outside the client modules: {rel}")
        if not _inside(root / rel, rel, root):
            return Refusal(f"path leaves the repo: {rel}")
        if (root / rel).stat().st_nlink > 1:  # its bytes may belong to a file outside the list
            return Refusal(f"hard link refused: {rel}")
    if sum((root / rel).stat().st_size for rel in rels) > SIZE_CAP:
        return Refusal("package over the 30 MB size cap")
    files = tuple((rel, (root / rel).read_bytes()) for rel in rels)
    if sum(len(data) for _, data in files) > SIZE_CAP:
        return Refusal("package over the 30 MB size cap")
    included = {_dotted(rel) for rel in rels if rel in modules}
    optional = _closure([f for f in files if f[0] in modules], included)
    if isinstance(optional, str):
        return Refusal(optional)
    return Plan(root, commit, files, tuple(missing), optional)


def plan(repo_root, commit):
    """Plan(files, missing) or Refusal; reads each file once, executes nothing."""
    try:
        return _plan(repo_root, commit)
    except Exception as exc:  # noqa: BLE001 - public functions never raise
        return Refusal(f"plan failed: {type(exc).__name__}")


def _out_dir(root, out):
    """Resolved output dir inside <root>/build/face_pack, or Refusal."""
    text = out if isinstance(out, str) else str(out)
    if not text or "\x00" in text:
        return Refusal("--out is empty")
    if text[:1] in "\\/" and text[1:2] in "\\/":
        return Refusal("--out may not be a UNC or device path")
    body = text[2:] if re.match(r"[A-Za-z]:[\\/]", text) else text
    if ":" in body:
        return Refusal("--out may not hold a stream or drive-relative part")
    for part in re.split(r"[\\/]+", body):
        if part in ("", ".", ".."):
            continue
        if part.endswith((".", " ")):
            return Refusal("--out part ends with a dot or space")
        if part.split(".")[0].rstrip(" ").upper() in RESERVED:
            return Refusal("--out holds a reserved device name")
    path = Path(text)
    resolved = (path if path.is_absolute() else root / path).resolve()
    base = (root / "build" / "face_pack").resolve()
    if resolved != base and base not in resolved.parents:
        return Refusal("--out must be inside build/face_pack")
    try:
        base.relative_to(root)
    except ValueError:
        return Refusal("build/face_pack leaves the repo")
    return resolved


def _zip_bytes(plan_):
    entries = [*plan_.files, *((rel, b"") for rel in STUBS)]
    entries.sort()
    manifest = {
        "v": 1,
        "commit": plan_.commit,
        "files": [{"path": rel, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}
                  for rel, data in entries],
        "missing": list(plan_.missing),
        "optional": list(plan_.optional),
    }
    text = json.dumps(manifest, sort_keys=True, indent=1, ensure_ascii=True) + "\n"
    entries.append(("manifest.json", text.encode("ascii")))
    entries.sort()
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for rel, data in entries:
            info = zipfile.ZipInfo(rel, ZIP_DATE)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            zf.writestr(info, data, compresslevel=9)
    return buf.getvalue()


def build(plan_, out_dir):
    """Write face_pack_<commit[:12]>.zip into out_dir; the zip Path or Refusal."""
    try:
        if not isinstance(plan_, Plan):
            return Refusal("not a plan")
        out = _out_dir(plan_.root, out_dir)
        if isinstance(out, Refusal):
            return out
        data = _zip_bytes(plan_)
        out.mkdir(parents=True, exist_ok=True)
        target = out / f"face_pack_{plan_.commit[:12]}.zip"
        tmp = out / f".{target.name}.part"
        tmp.write_bytes(data)
        os.replace(tmp, target)
        return target
    except Exception as exc:  # noqa: BLE001 - public functions never raise
        return Refusal(f"build failed: {type(exc).__name__}")


MM_WARNING = "QtMultimedia yok: dikte kapalı, yazı çalışır"


def preflight():
    """Warning lines for this machine's Qt; a missing QtMultimedia only turns dictation off."""
    try:
        import PySide6.QtMultimedia  # noqa: F401
    except Exception:  # noqa: BLE001 - public functions never raise
        return (MM_WARNING,)
    return ()


def _say(text, file=None):
    """Print in the stream's own encoding; what it cannot hold is escaped, never a crash."""
    stream = sys.stdout if file is None else file
    enc = getattr(stream, "encoding", None)
    print(text if enc is None else text.encode(enc, "backslashreplace").decode(enc), file=stream)


def main(argv=None, root=None):
    """CLI: exit 0 with the zip path printed, or 2 with the refusal reason."""
    parser = argparse.ArgumentParser(prog="python -m dev.face_pack.build")
    parser.add_argument("--commit", required=True)
    parser.add_argument("--out", required=True)
    try:
        args = parser.parse_args(argv)
    except SystemExit:
        return 2
    result = plan(REPO if root is None else root, args.commit)
    if not isinstance(result, Refusal):
        result = build(result, args.out)
    if isinstance(result, Refusal):
        _say(f"refused: {result.reason}")
        return 2
    for line in preflight():  # stderr: stdout stays the zip path alone; the exit code is unchanged
        _say(line, sys.stderr)
    _say(str(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
