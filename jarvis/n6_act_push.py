"""N6ACTPUSH1: push one two-key candidate to a local temp remote, once per sha.

Not wired: nothing in the app or the scripts calls this. ``n6_pushgate.push_main``
decides everything (both keys, the ancestor rule, CI, the forbidden diff) and
keeps refusing named and network remotes. This module adds only a git runner
for it and ``act``, which calls it at most once per sha.

What the caller injects into ``act``:

- ``taken_over(group)``: the takeover record check. Only the exact answer
  ``True`` for ``R19R20`` lets anything happen, so pass the record check's
  ``.on`` field, not its result object.
- ``claims.claim(sha)``: one atomic test-and-set across threads and processes,
  durable before it returns. ``True`` = taken by this call, ``False`` = already
  held. ``claims.release(sha)`` drops the claim this call took.
- ``git``: a ``Git`` runner, normally ``temp_git(root)``.
"""

from __future__ import annotations

import ctypes
import re
import threading
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from jarvis import owned_process
from jarvis.n6_ffrehearse import Git, GitUnavailable
from jarvis.n6_pushgate import Verdict, push_main
from jarvis.trusted_exec import resolve_trusted_executable, trusted_environment
from jarvis.work_checks import _drain, _spawn_owned

GROUP = "R19R20"
_TIMEOUT_S = 60.0
_REAP_S = 30.0  # after the kill: only for the handles to settle
_CAP = 16 * 1024 * 1024
_RUNNING_REPO = Path(__file__).resolve().parents[1]
_SHA = "[0-9a-f]{40}"
_SHA_RE = re.compile(_SHA)
_REMOTE = r"(?!-)[^\r\n]+"  # never an option in the remote's place
# Every git call push_main makes; one pattern per argument, nothing else runs.
_SHAPES = (
    ("rev-parse", "--verify", "--quiet", rf"(?:{_SHA}|FETCH_HEAD)\^\{{commit\}}"),
    ("show", "-s", "--format=%ct", _SHA),
    ("fetch", "--no-tags", _REMOTE, "refs/heads/main"),
    ("merge-base", "--is-ancestor", _SHA, _SHA),
    ("diff-tree", "-r", "-z", "--raw", "--no-renames", _SHA, _SHA),
    ("ls-tree", "-r", "-z", _SHA),
    ("show", rf"{_SHA}:jarvis/memory\.py"),
    ("push", _REMOTE, rf"{_SHA}:refs/heads/main"),
)
_PINS = tuple(x for pin in (
    "maintenance.auto=false", "log.showSignature=false", "push.followTags=false",
    "push.gpgSign=false", "push.recurseSubmodules=no", "fetch.recurseSubmodules=false",
    # The graph file can name other parents than the commits do, like a graft.
    "core.commitGraph=false") for x in ("-c", pin))
# The only config keys a repository may hold: what init and clone write, and keys that
# move nothing. Any other key can name another remote, store or work tree to write to.
_CONFIG_KEY = re.compile(
    r"core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|symlinks|precomposeunicode)"
    r"|remote\.[^/\\]+\.(?:url|fetch)|branch\..+\.(?:remote|merge)|user\.(?:name|email)|receive\.hiderefs"
    r"|push\.(?:followtags|gpgsign|recursesubmodules)|log\.showsignature")


class Act(NamedTuple):
    """``outcome``: ``nothing`` (not N6's), ``refused`` (no push), ``pushed`` or
    ``unknown`` (a push may have happened; the claim stays for a person)."""

    outcome: str
    reason: str
    sha: str = ""


def _shape_ok(args: tuple[str, ...]) -> bool:
    return any(len(args) == len(shape) and all(type(a) is str and re.fullmatch(p, a)
               for p, a in zip(shape, args, strict=True)) for shape in _SHAPES)


def _spawn(root: Path, cwd: Path, args: tuple[str, ...]) -> tuple[int, str]:
    """One bounded git process tree; raises rather than return a partial answer."""
    exe = resolve_trusted_executable("git", workspace=(root,))
    env = trusted_environment(forced={
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0", "GIT_CEILING_DIRECTORIES": str(root),
        # A replace ref would show the checks another commit than the one pushed.
        "GIT_NO_REPLACE_OBJECTS": "1",
        # The environment form, because a repository's own config can override protocol.allow.
        "GIT_ALLOW_PROTOCOL": "file"})
    # shortcut: a hook inside the temp remote still runs (git drops -c for the
    # receiving side), before any remote this module's caller did not create.
    argv = [exe.argv0(workspace=(root,)), "--no-pager", *_PINS,
            "-c", f"core.hooksPath={root / 'no-hooks'}", *args]
    popen, job = _spawn_owned(argv, env, cwd)
    out, err, over = bytearray(), bytearray(), [False]
    pipes = ((popen.stdout, out), (popen.stderr, err))
    readers = [threading.Thread(target=_drain, args=(stream, _CAP, sink, over), daemon=True)
               for stream, sink in pipes]
    try:
        for reader in readers:
            reader.start()
        rc = popen.wait(timeout=_TIMEOUT_S)
    finally:  # closing the job kills the whole tree, so the pipes end too
        owned_process._kernel32.CloseHandle(ctypes.c_void_p(job))
    popen.wait(timeout=_REAP_S)
    for reader, (stream, _sink) in zip(readers, pipes, strict=True):
        reader.join(timeout=_REAP_S)
        if reader.is_alive():
            raise GitUnavailable("git output did not end")
        if stream is not None:
            stream.close()
    if over[0]:
        raise GitUnavailable("git output over the cap")
    return rc, out.decode("utf-8", errors="replace").strip()


def _refuse_links(found: Path) -> None:
    """Refuse anything below ``found`` that git would write, or read history, through to another place."""
    folders = [found]
    for folder in folders:  # grows below
        for path in folder.iterdir():  # raises on a folder that cannot be listed
            shared = False
            if path.is_dir():
                folders.append(path)
            # A local clone shares object files; git never writes into one that exists.
            elif path.relative_to(found).parts[0] != "objects":
                shared = path.lstat().st_nlink > 1
            if shared or path.resolve().parts != path.parts:
                raise GitUnavailable("repository holds a link")
    if any((found / rel).exists() for rel in (".git", "info/grafts", "objects/info/alternates")):
        raise GitUnavailable("repository names a second repository or history")


def _git_dir(root: Path, place: Path) -> Path:
    """The real git directory of the repository at ``place``, wholly under ``root``.

    The caller gives git only this path. Given ``place`` itself, git would search
    parent folders for a cwd and try ``<place>.git`` for a remote. Paths compare by
    ``parts``: comparing Path objects folds case, and Windows can hold both names.
    """
    real = place.resolve(strict=True)
    if real.parts[:len(root.parts)] != root.parts:
        raise GitUnavailable("path is outside the temp root")
    found = (real / ".git").resolve() if (real / ".git").exists() else real
    if found.parts not in (real.parts, (real / ".git").parts):
        raise GitUnavailable("the .git entry leads to another place")
    # Also refuses a plain folder, a .git file and a commondir file: they name another directory.
    at = f"--git-dir={found}"
    rc, common = _spawn(root, found.parent, (at, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if rc != 0 or Path(common).resolve().parts != found.parts:
        raise GitUnavailable("repository is outside the temp root")
    _refuse_links(found)
    # --local lists the file's own keys, an include or a worktree config as the key that names it.
    rc, keys = _spawn(root, found, (at, "config", "--local", "--name-only", "-z", "--list"))
    if rc != 0 or any(k and not _CONFIG_KEY.fullmatch(k) for k in keys.split("\0")):
        raise GitUnavailable("repository config redirects a remote")
    return found


def temp_git(root: Path) -> Git:
    """The runner ``push_main`` needs, for repositories under the caller's temp ``root``.

    Making it does no work. The runner raises only ``GitUnavailable`` (the ``Git``
    contract): on a call push_main never makes, a path outside ``root``, a
    timeout or too much output. push_main turns that into a blocked verdict.
    """

    def run(cwd: Path, *args: str) -> tuple[int, str]:
        try:
            if not _shape_ok(args):
                raise GitUnavailable("not a push_main git call")
            base = Path(root).resolve(strict=True)
            if _RUNNING_REPO.is_relative_to(base) or base.is_relative_to(_RUNNING_REPO):
                raise GitUnavailable("the temp root overlaps the running checkout")
            local = _git_dir(base, cwd)
            if args[0] in ("fetch", "push"):
                args = (*args[:-2], str(_git_dir(base, Path(args[-2]))), args[-1])
            return _spawn(base, local, (f"--git-dir={local}", *args))
        except GitUnavailable:
            raise
        except Exception as exc:  # timeout, spawn refusal, missing path: one type for the caller
            raise GitUnavailable(type(exc).__name__) from exc

    return run


def act(candidate: object, taken_over: Callable[[str], object], claims: object, *, git: Git,
        repo: object, remote: object, approval_name: object, approval: object,
        author_lane: object, ci_state: Callable[[str, str], object],
        now: Callable[[], object]) -> Act:
    """Push ``candidate`` through ``push_main`` at most once; never raises."""
    try:
        yes = taken_over(GROUP)
    except Exception:  # noqa: BLE001 - an unreadable record is not a yes
        return Act("refused", "takeover_check_error")
    if yes is not True:
        return Act("nothing", "not_taken_over")
    # A branch name could move between two calls, so only a full sha can be claimed.
    if type(candidate) is not str or not _SHA_RE.fullmatch(candidate):
        return Act("refused", "candidate_not_a_sha")
    try:
        claim, release = claims.claim, claims.release  # type: ignore[attr-defined]
        claimed = claim(candidate)
    except Exception:  # noqa: BLE001 - it may have been taken; never act on a maybe
        return Act("refused", "claim_failed", candidate)
    if claimed is False:
        return Act("refused", "already_claimed", candidate)
    if claimed is not True:
        return Act("refused", "claim_failed", candidate)

    push_started = False

    def watched(cwd: Path, *args: str) -> tuple[int, str]:
        nonlocal push_started
        if args[0] == "push":
            push_started = True
        return git(cwd, *args)

    try:
        verdict = push_main(watched, repo, remote, candidate, approval_name, approval,
                            author_lane, ci_state, now)
    except Exception as exc:  # noqa: BLE001 - push_main promises not to; keep the claim if it does
        return Act("unknown", "push_main raised " + type(exc).__name__, candidate)
    if push_started and verdict == Verdict("pushed", verdict.reason, candidate):
        return Act("pushed", verdict.reason, candidate)
    # A failed push does not prove the remote stayed put: keep the claim.
    if push_started or verdict.status not in ("refused", "blocked"):
        return Act("unknown", verdict.reason, candidate)
    try:
        release(candidate)
    except Exception:  # noqa: BLE001 - the sha stays claimed; a person looks
        return Act("refused", "release_failed: " + verdict.reason, candidate)
    return Act("refused", verdict.reason, candidate)
