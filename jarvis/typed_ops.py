"""K180 typed operations: the only requests that may run without a card.

A request is a frozen dataclass from a fixed catalog. build() turns it into a RunSpec (an absolute exe
from the injected trusted table, an argv tuple for shell=False, the work folder as cwd) or a Refused with
a reason and a kind: "card" (the operator may still approve it) or "refuse" (never runs). Pure: no
subprocess, no file system, no clock. build() is lexical only; resolving real paths (junctions, links)
and re-checking them inside the work folder is the runner's job. shape_key() runs the same checks as
build() on the same trusted table, so a key exists exactly when build() returns a RunSpec (F7).
RunScript runs only a JARVIS script: it must carry the exact ScriptRecord (lines_silent True) for its path.
card_build() gives the RunSpec of a card-kind request the operator may approve (CMDRUN2C): only an
unrecorded .py script inside the work folder; every other request is refused there.

Runner contract: trusted = {"python": abs .exe, "git": abs .exe, "apps": {lower-case app id: abs .exe}},
supplied by JARVIS, never by the model; run argv with shell=False and cwd; cap the output; keep only the
list_dir lines where visible(line) is True (F8).
Shell text never comes here; cmd_guard never lets it run silently.
"""
from __future__ import annotations

import re
import string
from dataclasses import dataclass

from jarvis.cmd_guard import (
    MAX_WORKDIR_CHARS, _APP, _GIT_REV, _NOT_APPS, _RUNNABLE, _SECRET, _STORE_DIR, ScriptRecord, _area_parent,
    _bad_char, _fold, _in_area,
)

MAX_FIELD_CHARS = 1024
MAX_TEXT_BYTES = 8 * 1024
MAX_ID_CHARS = 64
CARD, REFUSE = "card", "refuse"
_UP = str.maketrans(string.ascii_lowercase, string.ascii_uppercase)
_ABS = re.compile(r"[A-Za-z]:\\")
_DEV = re.compile(r"(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])[ .]*(?:\..*)?", re.S)
_NAME_BAD = re.compile(r'[<>"|?*]|~\d')
# on the _fold-ed last part; Windows drops trailing dots/spaces and ":stream" names the same file
_KEYFILE = re.compile(r"\.(?:db|sqlite|sqlite3|crt|cer|pem|pfx|p12|key)[. ]*(?::|$)")


@dataclass(frozen=True)
class ListDir:
    path: str = ""  # "" is the work folder itself


@dataclass(frozen=True)
class ReadFile:
    path: str


@dataclass(frozen=True)
class SearchText:
    path: str
    pattern: str  # a plain substring, never a regex


@dataclass(frozen=True)
class WriteFile:
    path: str
    text: str


@dataclass(frozen=True)
class CopyFile:
    src: str
    dst: str


@dataclass(frozen=True)
class GitStatus:
    pass


@dataclass(frozen=True)
class GitLog:
    rev: str = ""
    path: str = ""


@dataclass(frozen=True)
class GitDiff:
    rev: str = ""
    path: str = ""


@dataclass(frozen=True)
class GitShow:
    rev: str = "HEAD"
    path: str = ""


@dataclass(frozen=True)
class LaunchApp:
    app_id: str


@dataclass(frozen=True)
class RunScript:
    path: str
    record: object = None  # the cmd_guard ScriptRecord of this exact script; anything else is a card


@dataclass(frozen=True)
class RunSpec:
    exe: str
    argv: tuple
    cwd: str


@dataclass(frozen=True)
class Refused:
    reason: str
    kind: str = REFUSE


class _No(Exception):
    def __init__(self, reason, kind=REFUSE):
        super().__init__(reason)
        self.reason, self.kind = reason, kind


def _key(seg):
    """Ordinal upper case of ASCII letters only, so ß, ı and the like stay themselves (F3); None when
    upper-casing changes the length. No casefold, no NFKC."""
    if len(seg.upper()) != len(seg):
        return None
    return seg.translate(_UP)


def _same(a, b):
    return len(a) == len(b) and all(_key(x) == _key(y) for x, y in zip(a, b))


def _field(v, name):
    if type(v) is not str or not v or len(v) > MAX_FIELD_CHARS or _bad_char(v):
        raise _No("field:" + name)
    if v[0] in "-/":
        raise _No("flag_like:" + name)  # F2
    return v


def _segs(rest):
    out = []
    for seg in rest.split("\\"):
        if seg in ("", ".", ".."):
            raise _No("component")
        if _DEV.fullmatch(seg.translate(_UP)):
            raise _No("device_name", CARD)  # F5
        if seg != seg.strip(" ") or seg.endswith(".") or _NAME_BAD.search(seg):
            raise _No("component")
        if _key(seg) is None:
            raise _No("case_length")  # F3
        out.append(seg)
    return out


def _split(v):
    """(drive or "", components) of v; UNC, \\\\?\\, \\\\.\\, rooted and any ":" after the drive are a card (F6)."""
    v = v.replace("/", "\\")
    if v.startswith("\\"):
        raise _No("unc_or_rooted", CARD)
    drive, rest = (v[:2], v[3:]) if _ABS.match(v) else ("", v)
    if ":" in rest:
        raise _No("colon", CARD)
    return drive, _segs(rest)


def _at(wd, segs):
    return "\\".join((*wd, *segs))


def _workdir(v):
    """Parts of the work folder: an absolute drive path outside the JARVIS area and the secret stores."""
    if type(v) is not str or not v or len(v) > MAX_WORKDIR_CHARS or _bad_char(v):
        raise _No("workdir")
    drive, segs = _split(v)
    if not drive:
        raise _No("workdir")
    wd = (drive, *segs)
    folded = tuple(_fold(p) for p in wd)
    joined = "\\".join(folded)
    if _in_area(folded) or _area_parent(folded) or _STORE_DIR.search(joined) or _SECRET.search(joined):
        raise _No("area_workdir")
    return wd


def _target(v, wd, name):
    """Parts of v under wd: v is relative to wd or strictly inside it, and not a protected name (F8)."""
    drive, segs = _split(_field(v, name))
    if drive:
        n = len(wd) - 1
        if len(segs) <= n or not _same((drive, *segs[:n]), wd):
            raise _No("outside_workdir", CARD)
        segs = segs[n:]
    if _protected(tuple(_fold(p) for p in (*wd, *segs))):
        raise _No("protected")
    return segs


def _protected(folded):
    """The one protected-name rule for targets and list_dir entries (F8): JARVIS area, secrets, stores,
    key/cert/db files."""
    joined = "\\".join(folded)
    return bool(_in_area(folded) or _SECRET.search(joined) or _STORE_DIR.search(joined)
                or _KEYFILE.search(folded[-1]))


def _recorded(rec, wd, segs):
    """True when rec is the exact ScriptRecord of the script at wd+segs and its lines classify silent."""
    if type(rec) is not ScriptRecord or rec.lines_silent is not True:
        return False
    v = rec.path
    if type(v) is not str or not v or len(v) > MAX_WORKDIR_CHARS or _bad_char(v):
        return False
    try:
        drive, rsegs = _split(v)
    except _No:
        return False
    return bool(drive) and _same((drive, *rsegs), (*wd, *segs))


def _writable(v, wd, name):
    segs = _target(v, wd, name)
    if any(_fold(s) == ".git" for s in segs) or _RUNNABLE.search(_fold(segs[-1])):
        raise _No("write_target")
    return segs


def _text(v):
    if type(v) is not str:
        raise _No("field:text")
    try:
        data = v.encode("utf-8")
    except UnicodeError:
        raise _No("field:text") from None
    if len(data) > MAX_TEXT_BYTES:
        raise _No("field:text")
    return data.hex()


def _rev(v):
    if type(v) is not str or len(v) > MAX_ID_CHARS or not v.isascii() or (v and not _GIT_REV.fullmatch(v.lower())):
        raise _No("rev")
    return (v,) if v else ()


def _exe(table, key, wd):
    """The absolute .exe the trusted table holds for key, never one in the work folder (F1, F4)."""
    v = table.get(key) if type(table) is dict else None
    try:
        if type(v) is not str or len(v) > MAX_WORKDIR_CHARS or _bad_char(v) or not _ABS.match(v):
            raise _No("exe")
        if v[-4:].lower() != ".exe":
            raise _No("exe")
        drive, segs = _split(v)
    except _No:
        raise _No("untrusted_exe:" + key) from None
    n = len(wd) - 1
    if len(segs) >= n and _same((drive, *segs[:n]), wd):
        raise _No("untrusted_exe:" + key)
    return _at((drive,), segs)


_OUT = "import os,shutil,sys\nsys.stdout.reconfigure(encoding='utf-8',errors='replace')\n"
_LIST = _OUT + "for n in sorted(os.listdir(sys.argv[1])):print(n)"
_READ = _OUT + "with open(sys.argv[1],encoding='utf-8',errors='replace') as f:sys.stdout.write(f.read(1048576))"
_SEARCH = _OUT + ("p=bytes.fromhex(sys.argv[2]).decode()\nwith open(sys.argv[1],encoding='utf-8',errors='replace') as f:\n"
                  " for i,l in enumerate(f,1):\n  if p in l:print(i,l,end='')")
_WRITE = _OUT + "with open(sys.argv[1],'w',encoding='utf-8',newline='') as f:f.write(bytes.fromhex(sys.argv[2]).decode())"
_COPY = _OUT + "shutil.copyfile(sys.argv[1],sys.argv[2])"
_DIFF = ("--no-ext-diff", "--no-textconv", "--no-color")
_GIT = {GitStatus: ("git_status", "status", ("--short",)), GitLog: ("git_log", "log", ("--oneline", "-n", "100")),
        GitDiff: ("git_diff", "diff", _DIFF), GitShow: ("git_show", "show", _DIFF)}
_PY = ("python",)


def _plan(req, wd, card=False):
    """(op name, folder parts, trusted-table key, argv after the exe) of a catalog request; raises _No."""
    kind = type(req)
    if kind is ListDir:
        segs = [] if req.path == "" else _target(req.path, wd, "path")
        return "list_dir", segs, _PY, ("-I", "-c", _LIST, _at(wd, segs))
    if kind is ReadFile:
        segs = _target(req.path, wd, "path")
        return "read_file", segs[:-1], _PY, ("-I", "-c", _READ, _at(wd, segs))
    if kind is SearchText:
        segs, pat = _target(req.path, wd, "path"), _field(req.pattern, "pattern").encode().hex()
        return "search_text", segs[:-1], _PY, ("-I", "-c", _SEARCH, _at(wd, segs), pat)
    if kind is WriteFile:
        segs, data = _writable(req.path, wd, "path"), _text(req.text)
        return "write_file", segs[:-1], _PY, ("-I", "-c", _WRITE, _at(wd, segs), data)
    if kind is CopyFile:
        src, dst = _target(req.src, wd, "src"), _writable(req.dst, wd, "dst")
        return "copy_file", dst[:-1], _PY, ("-I", "-c", _COPY, _at(wd, src), _at(wd, dst))
    if kind in _GIT:
        name, sub, flags = _GIT[kind]
        rev = () if kind is GitStatus else _rev(req.rev)
        segs = None if kind is GitStatus or req.path == "" else _target(req.path, wd, "path")
        root = _at(wd, ())
        return name, (segs or [None])[:-1], ("git",), (
            "--no-pager", "--literal-pathspecs", "--git-dir=" + root + "\\.git", "--work-tree=" + root,
            "-c", "core.fsmonitor=false", "-c", "log.showSignature=false", sub, *flags, *rev, "--",
            *(() if segs is None else (_at(wd, segs),)))
    if kind is LaunchApp:
        a = req.app_id
        if type(a) is not str or len(a) > MAX_ID_CHARS or not a.isascii() or not _APP.fullmatch(a.lower()):
            raise _No("app_id")
        stem = a.lower().removesuffix(".exe")
        if stem in _NOT_APPS or a.lower() in _NOT_APPS:
            raise _No("not_an_app")
        return "launch_app", [], ("apps", stem), ()
    if kind is RunScript:
        segs = _target(req.path, wd, "path")
        if not _fold(segs[-1]).endswith(".py"):
            raise _No("not_py")
        if not card and not _recorded(req.record, wd, segs):
            raise _No("script_record", CARD)  # a .py merely present in the work folder is never silent
        return "run_script", segs[:-1], _PY, ("-E", "-s", _at(wd, segs))
    raise _No("unknown_op")


def _spec(request, workdir, trusted, card=False):
    """(op name, folder parts, RunSpec) of a request; raises. build() and shape_key() share it (F7)."""
    wd = _workdir(workdir)
    name, folder, key, tail = _plan(request, wd, card)
    table = trusted if type(trusted) is dict else {}
    exe = _exe(table.get("apps") if key[0] == "apps" else table, key[-1], wd)
    return name, (*wd, *folder), RunSpec(exe, (exe, *tail), _at(wd, ()))


def build(request, workdir, trusted):
    """RunSpec for a catalog request inside workdir with the exe from trusted, else Refused; never raises."""
    try:
        return _spec(request, workdir, trusted)[2]
    except _No as no:
        return Refused(no.reason, no.kind)
    except Exception:
        return Refused("internal")


def card_build(request, workdir, trusted):
    """RunSpec of a card-kind request (an unrecorded .py script), else Refused (kind "refuse"); never raises.

    A request build() runs silently is "not_a_card"; a refused one keeps its refusal.
    """
    try:
        plain = build(request, workdir, trusted)
        if type(plain) is RunSpec:
            return Refused("not_a_card")
        if plain.kind != CARD:
            return plain
        if plain.reason != "script_record":
            # path-shape cards (device name, colon, UNC, outside the work folder) cannot be re-checked inside it
            return Refused("card_not_runnable:" + plain.reason)
        return _spec(request, workdir, trusted, card=True)[2]
    except _No as no:
        return Refused(no.reason)
    except Exception:
        return Refused("internal")


def shape_key(request, workdir, trusted):
    """"op:<name>|in:<folder>" exactly when build() returns a RunSpec for the same inputs, else None (F7);
    shell text has none."""
    try:
        name, folder, _spec_ = _spec(request, workdir, trusted)
        return "op:%s|in:%s" % (name, "\\".join(_key(s) for s in folder))
    except Exception:
        return None


def visible(name):
    """False for a directory entry list_dir output must not show (F8); the runner drops those lines."""
    try:
        if type(name) is not str or not name or len(name) > MAX_FIELD_CHARS or _bad_char(name):
            return False
        if "\\" in name or "/" in name:
            return False
        return not _protected(("c:", _fold(name)))
    except Exception:
        return False
