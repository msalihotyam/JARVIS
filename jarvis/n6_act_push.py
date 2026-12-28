"""N6ACTPUSH1: push one two-key candidate to a local temp remote, once per sha.

Its one caller is the conveyor's push hook. ``n6_pushgate.push_main``
decides everything (both keys, the ancestor rule, CI, the forbidden diff) and
takes only a local path or the pinned address. This module adds the git runners
for it and ``act``, which calls it at most once per sha and lets through only the
push that ``n6_pushgate.push_args`` names for that sha and remote.

What the caller injects into ``act``:

- ``taken_over(group)``: the takeover record check. Only the exact answer
  ``True`` for ``R19R20`` lets anything happen, so pass the record check's
  ``.on`` field, not its result object.
- ``claims.claim(sha, remote)``: one atomic test-and-set across threads and processes,
  durable before it returns; it records ``remote`` and the calling process (so that
  another process with the same number is told apart) with the claim in the same step.
  ``True`` = taken by this call, ``False`` = already held. ``remote`` is the pinned URL
  or the path as text, ``None`` for a remote that is neither (``push_main`` refuses it).
  ``claims.remote_of(sha)`` gives that text back, ``None`` when the claim names none.
  ``claims.release(sha)`` drops the claim this process owns.
- ``claims.adopt(sha, remote)``: one atomic step on a held claim. ``True`` = this process
  owns it now, because the claim was made for ``remote`` (compared as text in the same
  step) and its owner is proven to have ended or already was this process. Any other
  answer = another process may still work on it, or the claim is not held any more or is
  one for another remote; the owner stays as it was.
- ``claims.settle(sha)`` records durably that the sha stands on the claim's remote, and
  raises when it cannot; the claim stays held for good. ``claims.settled(sha)`` is
  exactly ``True`` after that, in every process, and exactly ``False`` before.
- ``facts``: handed to ``push_main`` as they are; see ``n6_pushgate.facts_refusal``.
- ``git``: a ``Git`` runner: ``temp_git(root)`` for a temporary local remote,
  ``pinned_git(root)`` for the pinned address (its calls to the remote run only with the
  switch of its own). Both take a whole repository only; a worktree checkout is no valid
  source or remote.
- ``repo``: one ``act`` call per source clone, because calls in one clone share
  its FETCH_HEAD; who wires this makes a fresh ``git clone --no-local`` for each call.
- ``remote``: a bare repository our own code just made; one whose folders were
  renamed or edited by hand is an accepted limit (decision of 22 Dec 2026, series
  N6ACTPUSH1), because it can end as ``unknown`` with the claim kept, never as a
  false ``pushed``.

A claim that is held although this process never had the sha in hand is refused
when it is settled, and when ``adopt`` does not give it to this process. Else a process
that ended in the middle left it. ``act`` then reads remote main and pushes nothing: the
sha is there, ``pushed`` and settled; it is not, the claim is freed and a later call may
try again; not readable, or no exact ``refs/heads/main`` there (or another
ref with that ending), the claim stays. Only the remote the claim was made for can
settle it: a question with another remote, or a claim that names none (written before
the remote was recorded), is refused without a git call and the claim stays. Such a
question, and one whose local paths are not two whole repositories that can be read, is
refused before ``adopt``, so the claim stays free for the process that asks right; only
what git itself says shows after it. The text is compared as it is, so another spelling of one path is another
remote, and a new repository at the same path is not told apart. A claim made for the
pinned address is never read or freed here: it stays for a person.
"""

from __future__ import annotations

import ctypes
import os
import re
import shlex
import threading
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

from jarvis import owned_process
from jarvis.n6_ffrehearse import Git, GitUnavailable
from jarvis.n6_pushgate import _CONFIG_KEYS, PINNED_REMOTE, Verdict, push_args, push_main
from jarvis.trusted_exec import resolve_trusted_executable, trusted_environment
from jarvis.work_checks import CheckRefused, _drain, _spawn_owned

GROUP = "R19R20"
_TIMEOUT_S = 60.0
_VERIFY_S = 180.0  # for verify-pack, which reads every object of the source
_REAP_S = 30.0  # after the kill: only for the handles to settle
_CAP = 16 * 1024 * 1024
_MAX_ENTRIES = 10_000  # files and folders in one git directory; a --no-local clone has one pack
_RUNNING_REPO = Path(__file__).resolve().parents[1]
_SHA = "[0-9a-f]{40}"
_SHA_RE = re.compile(_SHA)
_DRIVE = re.compile("[A-Za-z]:")
_PACK_FILE = re.compile(rf"(pack-{_SHA})\.(pack|idx|rev)")
_MAIN_LINE = re.compile(rf"{_SHA}\trefs/heads/main")
_REMOTE = r"(?!-)[^\r\n]+"  # never an option in the remote's place
# Every git call push_main makes, and the ls-remote of _on_remote_main; one pattern per argument, nothing else runs.
_READS = (
    ("rev-parse", "--verify", "--quiet", rf"(?:{_SHA}|FETCH_HEAD)\^\{{commit\}}"),
    ("show", "-s", "--format=%ct", _SHA),
    ("merge-base", "--is-ancestor", _SHA, _SHA),
    ("diff-tree", "-r", "-z", "--raw", "--no-renames", _SHA, _SHA),
    ("ls-tree", "-r", "-z", _SHA),
    ("show", rf"{_SHA}:jarvis/memory\.py"),
)
_SHAPES = (
    *_READS,
    ("ls-remote", _REMOTE, "refs/heads/main"),
    ("fetch", "--no-tags", _REMOTE, "refs/heads/main"),
    ("push", _REMOTE, rf"{_SHA}:refs/heads/main"),
)
_PINNED_SHAPES = (
    *_READS,
    ("config", "--includes", "-z", "--get-regexp", re.escape(_CONFIG_KEYS)),
    ("ls-remote", re.escape(PINNED_REMOTE), "refs/heads/main"),
    ("fetch", "--no-tags", re.escape(PINNED_REMOTE), "refs/heads/main"),
    ("push", *(re.escape(a).replace("SHA", _SHA) for a in push_args(PINNED_REMOTE, "SHA"))),
)
_PINS = tuple(x for pin in (
    "maintenance.auto=false", "log.showSignature=false", "push.followTags=false",
    "push.gpgSign=false", "push.recurseSubmodules=no", "fetch.recurseSubmodules=false",
    # The gate's own fetch adds a pack, never the loose files _refuse_links refuses in the source.
    "fetch.unpackLimit=1", "transfer.unpackLimit=1",
    # The graph file can name other parents than the commits do, like a graft.
    "core.commitGraph=false",
    # A .rev file is a second statement about where objects lie in a pack.
    "pack.readReverseIndex=false") for x in ("-c", pin))
# The one credential helper of the conveyor's own push on this PC (the user's git config names it for github.com).
_GH = r"C:\Program Files\GitHub CLI\gh.exe"
_HELPER = "credential.https://github.com.helper="
# For the calls to the pinned address alone. No system or user config is read for them, so what the way out
# needs is said here; an empty helper clears the list, and the empty proxy, header and askpass mean none.
_WAY_OUT = tuple(x for pin in (
    "http.followRedirects=false", "http.sslVerify=true", "http.sslBackend=schannel", "http.proxy=",
    "http.extraHeader=", "http.emptyAuth=false", "core.askPass=", "credential.helper=", _HELPER,
    f"{_HELPER}!'{_GH}' auth git-credential") for x in ("-c", pin))
_USER_INFO = re.compile(r"://[^/\s]*@")
# The shas whose claim this process took or is resolving. Empty after a restart, which is how
# an abandoned claim is told from our own; claim and mark are one step under the lock.
_LOCK = threading.Lock()
_OURS: set[str] = set()
# The only config keys a repository may hold: what init and clone write, and keys that
# move nothing. Any other key can name another remote, store or work tree to write to.
_CONFIG_KEY = re.compile(
    r"core\.(?:repositoryformatversion|filemode|bare|logallrefupdates|ignorecase|symlinks|precomposeunicode)"
    r"|remote\.[^/\\]+\.(?:url|fetch)|branch\..+\.(?:remote|merge)|user\.(?:name|email)"
    r"|push\.(?:followtags|gpgsign|recursesubmodules)|log\.showsignature")


class Act(NamedTuple):
    """``outcome``: ``nothing`` (not N6's), ``refused`` (no push), ``pushed`` (also when
    an earlier process pushed it) or ``unknown`` (a push may have happened; the claim stays for a person)."""

    outcome: str
    reason: str
    sha: str = ""


def _shape_ok(args: tuple[str, ...], shapes: tuple[tuple[str, ...], ...] = _SHAPES) -> bool:
    return any(len(args) == len(shape) and all(type(a) is str and re.fullmatch(p, a)
               for p, a in zip(shape, args, strict=True)) for shape in shapes)


class NotPushed(GitUnavailable):
    """Remote main is not shown to hold the approved commit. act() gives this name as its reason."""


class NothingSent(NotPushed):
    """Raised before git is told to push, so act() may release the claim."""


def _spawn(root: Path, cwd: Path, args: tuple[str, ...], *, out_to_pinned: bool = False) -> tuple[int, str]:
    """One bounded git process tree; raises rather than return a partial answer.

    ``out_to_pinned``: https instead of local files, with ``_WAY_OUT`` and no other source of a credential.
    """
    exe = resolve_trusted_executable("git", workspace=(root,))
    env = trusted_environment(forced={
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0", "GIT_CEILING_DIRECTORIES": str(root),
        # A replace ref would show the checks another commit than the one pushed.
        "GIT_NO_REPLACE_OBJECTS": "1",
        # The environment form, because a repository's own config can override protocol.allow.
        "GIT_ALLOW_PROTOCOL": "https" if out_to_pinned else "file",
        # Below a regular file there is no home folder, so git finds no .netrc with another credential.
        **({"GCM_INTERACTIVE": "never", "HOME": str(cwd / "HEAD" / "none")} if out_to_pinned else {})})
    argv = [exe.argv0(workspace=(root,)), "--no-pager", *_PINS, *(_WAY_OUT if out_to_pinned else ()),
            # Below a regular file no hook can exist. Git reads "/dev/null" as <drive>:/dev/null, where one can.
            "-c", f"core.hooksPath={cwd / 'HEAD' / 'none'}", *args]
    popen, job = _spawn_owned(argv, env, cwd)
    out, err, over = bytearray(), bytearray(), [False]
    pipes = ((popen.stdout, out), (popen.stderr, err))
    readers = [threading.Thread(target=_drain, args=(stream, _CAP, sink, over), daemon=True)
               for stream, sink in pipes]
    try:
        for reader in readers:
            reader.start()
        rc = popen.wait(timeout=_VERIFY_S if "verify-pack" in args else _TIMEOUT_S)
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
    return rc, out.decode("utf-8", errors="replace").rstrip("\r\n")  # a name may end in another blank


def _plain(path: Path) -> Path:
    """``path`` resolved. Refused unless it is on a local drive, with no link in any part."""
    str(path).encode()  # half a character pair raises: git would get another name, so another folder
    # Before anything touches it: a look at a network or device name already opens it.
    if not path.is_absolute() or not _DRIVE.fullmatch(path.drive):
        raise GitUnavailable("not an absolute path on a local drive")
    for part in reversed((path, *path.parents)):  # top down, so that no look goes through a link
        if part.lstat().st_reparse_tag:
            raise GitUnavailable("path goes through a link")
    real = path.resolve(strict=True)
    if not _DRIVE.fullmatch(real.drive):  # a drive letter can stand for a network folder
        raise GitUnavailable("not an absolute path on a local drive")
    return real


def _refuse_links(found: Path, source: bool = False) -> None:
    """Refuse anything below ``found`` that git would write, or read history, through to another place.

    In the ``source`` also every loose object: git believes its file name and does
    not compare the content, so the gate could read other bytes than the sha names.
    """
    folders, count = [found], 0
    for folder in folders:  # grows below
        with os.scandir(folder) as entries:  # raises on a folder that cannot be listed
            for entry in entries:
                count += 1
                if count > _MAX_ENTRIES:
                    raise GitUnavailable("repository holds too many entries")
                path = folder / entry.name
                # From the listing itself, which never follows a link: no look per object file.
                if entry.stat(follow_symlinks=False).st_reparse_tag:
                    raise GitUnavailable("repository holds a link")
                if source and folder == found / "objects" and entry.name not in ("pack", "info"):
                    raise GitUnavailable("loose objects: make the source with git clone --no-local")
                if entry.is_dir(follow_symlinks=False):
                    folders.append(path)
                # A local clone shares object files; git never writes into one that exists.
                # The listing has no link count and can lag, so the few files outside objects get a look.
                elif path.relative_to(found).parts[0] != "objects":
                    info = path.lstat()
                    if info.st_reparse_tag or info.st_nlink > 1:
                        raise GitUnavailable("repository holds a link")
    if any((found / rel).exists() for rel in (".git", "info/grafts", "objects/info/alternates")):
        raise GitUnavailable("repository names a second repository or history")
    if source and (found / "shallow").exists():  # cut history: merge-base would deny a sha that landed
        raise GitUnavailable("the source is a shallow clone")


def _git_dir(root: Path, place: Path, source: bool = False) -> Path:
    """The real git directory of the repository at ``place``, wholly under ``root``. Starts no git.

    The caller gives git only this path. Given ``place`` itself, git would search
    parent folders for a cwd and try ``<place>.git`` for a remote. Paths compare by
    ``parts``: comparing Path objects folds case, and Windows can hold both names.
    """
    # shortcut: a folder swapped for a junction between this check and git's own open is
    # an accepted limit (decision of 22 Dec 2026, series N6ACTPUSH1).
    real = _plain(place)
    if real.parts[:len(root.parts)] != root.parts:
        raise GitUnavailable("path is outside the temp root")
    found = real / ".git"
    if not found.exists(follow_symlinks=False):
        found = real
    elif found.lstat().st_reparse_tag:
        raise GitUnavailable("the .git entry leads to another place")
    if found.is_dir():
        _refuse_links(found, source)  # first, so that no line below follows a link
    # A .git file or a commondir file names another folder, and git would go and read it.
    if (not (found / "HEAD").is_file() or not (found / "objects").is_dir()
            or not (found / "refs").is_dir() or (found / "commondir").exists()):
        raise GitUnavailable("repository is outside the temp root or not a whole one "
                             "(a worktree checkout is not valid here)")
    return found


def _ask_git(root: Path, found: Path) -> None:
    """Refuse a checked git directory whose config redirects, or that git itself does not accept."""
    # Read as a plain file, from no repository: git follows an include as soon as it opens the repository.
    rc, keys = _spawn(root, found, (f"--git-dir={found / 'HEAD' / 'none'}", "config", "--file", str(found / "config"),
                                    "--no-includes", "--name-only", "-z", "--list"))
    if rc != 0:
        raise GitUnavailable("repository config redirects a remote")
    for key in keys.split("\0"):
        if key and not _CONFIG_KEY.fullmatch(key):  # the middle part can be an address with user info
            raise GitUnavailable("repository config redirects a remote: "
                                 f"{key.partition('.')[0]}.{key.rpartition('.')[2]}")
    # A remote path git does not accept makes it try <path>.git next.
    rc, common = _spawn(root, found, (f"--git-dir={found}", "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if rc != 0 or Path(common).parts != found.parts:
        raise GitUnavailable("repository is outside the temp root or git does not accept it")


def _check_packs(root: Path, local: Path, checked: dict[str, list[tuple[str, int, int]]]) -> None:
    """Have git compute every object id of the source from the pack content, before any object is read.

    Git believes a pack index, so a changed one could show the gate other bytes
    than the sha names. ``checked`` holds the pack listing that already passed:
    only a new name, size or change time leads to a second check. A rewrite that
    keeps all three needs a second program in the root: accepted limit (22 Dec 2026).
    """
    objects = local / "objects"
    if any((objects / "info" / name).exists() for name in ("commit-graph", "commit-graphs")):
        raise GitUnavailable("the source holds a commit-graph")
    found, listing = set(), []
    for path in sorted((objects / "pack").iterdir()):
        name = _PACK_FILE.fullmatch(path.name)
        if not name or not path.is_file():
            raise GitUnavailable("the source holds another file than packs: " + path.name)
        info = path.lstat()  # not from the folder listing, which can lag
        found.add(name.groups())
        listing.append((path.name, info.st_size, info.st_mtime_ns))
    stems = sorted({stem for stem, _ in found})
    if any((stem, kind) not in found for stem in stems for kind in ("pack", "idx")):
        raise GitUnavailable("the source holds a pack without its index or an index without its pack")
    if stems and checked.get(str(local)) != listing:
        if _spawn(root, local, (f"--git-dir={local}", "verify-pack", *(f"objects/pack/{stem}.idx" for stem in stems)))[0]:
            raise GitUnavailable("a pack of the source does not hold what its index says")
        checked[str(local)] = listing


def _only_a_commit(root: Path, local: Path, sha: str) -> None:
    """Refuse a push whose sha git could read as a ref name, or that is no commit."""
    at = f"--git-dir={local}"
    rc, refs = _spawn(root, local, (at, "for-each-ref", "--format=%(refname)"))
    if rc != 0 or any(_SHA_RE.fullmatch(name) for name in refs.lower().replace("\n", "/").split("/")):
        raise NothingSent("a ref is named like a commit id")
    if _spawn(root, local, (at, "cat-file", "-t", sha)) != (0, "commit"):
        raise NothingSent("the approved sha is not a commit")


def _start_push(root: Path, local: Path, args: tuple[str, ...], sent: list[bool],
                **way_out: bool) -> tuple[int, str]:
    """The one start of a push. ``sent`` is filled directly before git is told to push."""
    sent.append(True)
    try:
        return _spawn(root, local, (f"--git-dir={local}", *args), **way_out)
    except CheckRefused as exc:
        if exc.code != "spawn_failed":  # the other codes can also come after the process existed
            raise
        raise NothingSent("the push process was not created") from exc


def _to_pinned(root: Path, local: Path, args: tuple[str, ...], sent: list[bool]) -> tuple[int, str]:
    """One call to the pinned address. Only ``push_main``'s next ls-remote says what a push did."""
    gh = resolve_trusted_executable("gh", configured=_GH, workspace=(root,))
    if gh is None or gh.path.lower() != _GH.lower():  # else another program would be asked for the credential
        raise GitUnavailable("the credential helper of the conveyor's push is not at its place")
    if args[0] == "push":
        _only_a_commit(root, local, args[-1].partition("^")[0])
        rc, out = _start_push(root, local, args, sent, out_to_pinned=True)
    else:
        rc, out = _spawn(root, local, (f"--git-dir={local}", *args), out_to_pinned=True)
    if _USER_INFO.search(out):
        raise GitUnavailable("git answered with an address that holds user info")
    return rc, out


def _push(root: Path, local: Path, remote: Path, sha: str, sent: list[bool]) -> tuple[int, str]:
    """Push exactly the commit ``sha`` to remote main and believe only what the remote shows after it."""
    _only_a_commit(root, local, sha)
    at = f"--git-dir={local}"
    look = (at, "ls-remote", str(remote), "refs/heads/main")
    # ls-remote also lists every ref that only ends in this name, and git could move that one instead.
    seen, shown = _spawn(root, local, look)
    if seen != 0 or not _MAIN_LINE.fullmatch(shown):
        raise NothingSent("remote does not show refs/heads/main and no other ref with that ending")
    # The disk ignores case: git would write main into the file of a ref named MAIN.
    rc, refs = _spawn(root, remote, (f"--git-dir={remote}", "for-each-ref", "--format=%(refname)"))
    if rc != 0 or any(name.lower() == "refs/heads/main" != name for name in refs.split("\n")):
        raise NothingSent("a remote ref differs from refs/heads/main only in case")
    # Git drops -c for the receiving side, so the remote's own hooks are switched off there.
    receive = f"git -c core.hooksPath={shlex.quote(str(remote / 'HEAD' / 'none'))} receive-pack"
    # An object expression, never a ref name: git takes a bare sha for a branch of that name first.
    rc, out = _start_push(root, local, ("push", f"--receive-pack={receive}", str(remote),
                                        f"{sha}^{{commit}}:refs/heads/main"), sent)
    if rc != 0:
        return rc, out
    seen, shown = _spawn(root, local, look)
    if seen != 0 or shown != f"{sha}\trefs/heads/main":
        raise NotPushed("remote main does not show the approved commit")
    return rc, out


def temp_git(root: Path) -> Git:
    """The runner ``push_main`` needs, for whole repositories under the caller's temp ``root``.

    ``root``, the repository and the remote are paths on a local drive with no link
    in any part. A worktree checkout (its .git is a file) is refused, and so is a
    source repository with loose objects: make it with ``git clone --no-local``.
    Before the first read, and again when its packs changed, git computes every
    object id of the source from the content.

    Making it does no work. The runner raises only ``GitUnavailable`` (the ``Git``
    contract): on a call push_main never makes, a path outside ``root``, a
    timeout or too much output. push_main turns that into a blocked verdict.
    """
    return _runner(root, _SHAPES)


def pinned_git(root: Path, *, remote_calls: bool = False) -> Git:
    """The runner of the live push: the calls ``push_main`` makes for ``PINNED_REMOTE``, no other.

    The source is held to the same rules as in ``temp_git``, and its config is read
    for the gate. The three calls that go to the remote (fetch, ls-remote, push) are refused
    before any git starts, unless the caller hands in ``remote_calls=True``. Only the conveyor's
    push hook does, once every takeover record and both keys are valid.
    """
    return _runner(root, _PINNED_SHAPES, remote_calls=remote_calls is True)


def _runner(root: Path, shapes: tuple[tuple[str, ...], ...], *, remote_calls: bool = False) -> Git:
    checked: dict[str, list[tuple[str, int, int]]] = {}  # by name: Path keys fold case

    def run(cwd: Path, *args: str) -> tuple[int, str]:
        sent: list[bool] = []
        try:
            if not _shape_ok(args, shapes):
                raise GitUnavailable("not a push_main git call")
            pinned = PINNED_REMOTE in args
            if pinned and not remote_calls:
                raise GitUnavailable("calls to the pinned remote are not switched on")
            base = _plain(Path(root))
            if _RUNNING_REPO.is_relative_to(base) or base.is_relative_to(_RUNNING_REPO):
                raise GitUnavailable("the temp root overlaps the running checkout")
            local = _git_dir(base, cwd, source=True)
            remote = (_git_dir(base, Path(args[-2]))
                      if args[0] in ("ls-remote", "fetch", "push") and not pinned else None)
            _ask_git(base, local)  # the first git start, after every look at both folders
            _check_packs(base, local, checked)
            if pinned:
                return _to_pinned(base, local, args, sent)
            if remote:
                _ask_git(base, remote)
                # Git would move the ref main points to, and ls-remote would still show main with the commit.
                if _spawn(base, remote, (f"--git-dir={remote}", "symbolic-ref", "-q", "refs/heads/main"))[0] != 1:
                    raise GitUnavailable("remote main is a symbolic ref")
                if args[0] == "push":
                    return _push(base, local, remote, args[-1].partition(":")[0], sent)
                args = (*args[:-2], str(remote), args[-1])
            if args[0] == "diff-tree":  # a .gitmodules can tell git to leave a submodule entry out of the list
                args = (args[0], "--ignore-submodules=none", *args[1:])
            return _spawn(base, local, (f"--git-dir={local}", *args))
        except NotPushed:
            raise
        except Exception as exc:  # timeout, spawn refusal, missing path: one type for the caller
            why = str(exc) if isinstance(exc, GitUnavailable) else type(exc).__name__
            # A push that failed before git was told to push moved nothing, so act() may release the claim.
            raise (NothingSent if args[:1] == ("push",) and not sent else GitUnavailable)(why) from exc

    return run


def _release(release: Callable[[str], object], sha: str) -> None:
    with _LOCK:
        release(sha)
        _OURS.discard(sha)


def _remote_id(remote: object) -> str | None:
    """The remote as the gate names it: the pinned URL or an absolute local path; ``None`` for anything else."""
    if type(remote) is str:
        return PINNED_REMOTE if remote == PINNED_REMOTE else None
    if type(remote) is not type(Path()) or not remote.is_absolute():
        return None
    name = str(remote)
    return None if name.replace("\\", "/").startswith("//") else name


def _answer(got: object) -> tuple[int, str]:
    """One git answer, only as an exact pair of int and str; any other shape raises."""
    if type(got) is not tuple or len(got) != 2 or type(got[0]) is not int or type(got[1]) is not str:
        raise GitUnavailable("git gave no (int, str) answer")
    return got[0], got[1]


def _local_paths(repo: object, remote: str | None) -> tuple[Path, str]:
    """``repo`` and the ``_remote_id`` ``remote`` when both have the form of a local path; else raises."""
    if not isinstance(repo, Path) or not repo.is_absolute() or remote is None or remote == PINNED_REMOTE:
        raise GitUnavailable("repo and remote must be absolute local paths")
    return repo, remote


def _on_remote_main(git: Git, repo: object, remote: str | None, sha: str) -> bool:
    """Whether remote main holds ``sha`` now; anything but a clear answer raises. ``remote`` is a ``_remote_id``."""
    repo, remote = _local_paths(repo, remote)
    # With no main there, fetch takes a ref that only ends in this name, so the exact line comes first, as in _push.
    rc, shown = _answer(git(repo, "ls-remote", remote, "refs/heads/main"))
    if rc != 0 or not _MAIN_LINE.fullmatch(shown):
        raise GitUnavailable("remote does not show refs/heads/main and no other ref with that ending")
    if _answer(git(repo, "fetch", "--no-tags", remote, "refs/heads/main"))[0] != 0:
        raise GitUnavailable("fetch failed")
    rc, out = _answer(git(repo, "rev-parse", "--verify", "--quiet", "FETCH_HEAD^{commit}"))
    main = out.strip()
    if rc != 0 or not _SHA_RE.fullmatch(main):
        raise GitUnavailable("no remote main")
    if main != shown[:40]:
        raise GitUnavailable("the fetched commit is not the one remote main shows")
    # merge-base peels a tag to its commit, and a tag's sha never is what main holds.
    rc, out = _answer(git(repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}"))
    if rc != 0 or out.strip() != sha:
        raise GitUnavailable("the claimed sha is not a commit here")
    rc = _answer(git(repo, "merge-base", "--is-ancestor", sha, main))[0]
    if rc not in (0, 1):
        raise GitUnavailable("merge-base failed")
    return rc == 0


def _unreadable(exc: Exception) -> str:
    return "claim_open: remote main unreadable: " + type(exc).__name__


def _settled_why(done: object) -> str:
    """The refusal a ``settled`` answer calls for; "" for the exact answer that nothing is settled."""
    if done is False:
        return ""
    return "already_settled: recorded as standing on remote main" if done is True else "claim_failed"


def _remote_why(made_for: object, asked: str | None) -> str:
    """The refusal when ``made_for``, what the claim records, is no remote or another than ``asked``; else "".

    ``asked`` None (no usable remote) is left to ``_local_paths``."""
    if type(made_for) is not str or not made_for:
        return "claim_open_no_remote: the claim names no remote; a person must check and settle it"
    if asked is not None and made_for != asked:
        return "claim_open_other_remote: the claim was made for another remote; ask with that one"
    return ""


def _adoption_refusal(sha: str, repo: object, asked: str | None, adopt: Callable[[str, str], object],
                      settled: Callable[[str], object], remote_of: Callable[[str], object]) -> str:
    """Take over the open claim on ``sha``; "" only when this process owns it now and may read the remote.

    Runs in one hold of ``_LOCK``. What shows without git that a question cannot settle the claim is
    checked before ``adopt``, which moves the ownership and would shut out the process that can."""
    why = _settled_why(settled(sha)) or _remote_why(remote_of(sha), asked)
    if why:
        return why
    try:
        source, remote = _local_paths(repo, asked)
        for place in (source, Path(remote)):  # each its own root: the runner's root is not known here
            _git_dir(_plain(place), place, source=place is source)
    except Exception as exc:  # noqa: BLE001 - the answer a failed read gives, only earlier
        return _unreadable(exc)
    adopted = adopt(sha, remote)  # by name: the claim read above may be gone and another one held
    why = _settled_why(settled(sha))  # again: the owner may settle until adopt answers
    if why:
        return why
    if adopted is not True:
        return "claim_open_owner: another process may still work on this sha"
    return _remote_why(remote_of(sha), asked)  # again: it may be another claim than the one read before


def _pushed(settle: Callable[[str], object], reason: str, sha: str) -> Act:
    """``sha`` is shown on the remote; record that, so that no later process reports or reads it again."""
    try:
        settle(sha)
    except Exception:  # noqa: BLE001 - the push is real and the claim stays held, so nothing is repeated
        reason = "settle_failed: " + reason
    return Act("pushed", reason, sha)


def _resolve_open_claim(git: Git, repo: object, remote: str | None, sha: str,
                        release: Callable[[str], object], settle: Callable[[str], object]) -> Act:
    """The adopted and marked claim an ended process left on ``sha``, settled by remote main. Never pushes."""
    try:
        there = _on_remote_main(git, repo, remote, sha)
    except Exception as exc:  # noqa: BLE001 - not read is not "not there"
        with _LOCK:
            _OURS.discard(sha)  # this call's own mark; the next call reads again
        return Act("refused", _unreadable(exc), sha)
    if there:
        return _pushed(settle, "found on remote main after a restart", sha)
    try:
        _release(release, sha)
    except Exception:  # noqa: BLE001 - the sha stays claimed; a person looks
        return Act("refused", "release_failed: not on remote main after a restart", sha)
    return Act("refused", "claim_freed: not on remote main after a restart", sha)


def act(candidate: object, taken_over: Callable[[str], object], claims: object, *, git: Git,
        repo: object, remote: object, approval_name: object, approval: object,
        author_lane: object, ci_state: Callable[[str, str], object],
        now: Callable[[], object], facts: object) -> Act:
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
    asked = _remote_id(remote)
    try:
        claim, release, remote_of = claims.claim, claims.release, claims.remote_of  # type: ignore[attr-defined]
        adopt, settle, settled = claims.adopt, claims.settle, claims.settled  # type: ignore[attr-defined]
        if not all(callable(f) for f in (claim, release, remote_of, adopt, settle, settled)):
            return Act("refused", "claim_failed", candidate)
        with _LOCK:
            claimed = claim(candidate, asked)
            abandoned = claimed is False and candidate not in _OURS
            why = _adoption_refusal(candidate, repo, asked, adopt, settled, remote_of) if abandoned else ""
            # Marked only when this call owns the claim: a mark on a refusal could be taken for, and
            # dropped with, the mark of a caller that claims the sha once its owner lets go of it.
            if claimed is True or (abandoned and not why):
                _OURS.add(candidate)  # a second caller stops here, also while the remote is read
    except Exception:  # noqa: BLE001 - it may have been taken; never act on a maybe
        return Act("refused", "claim_failed", candidate)
    if why:
        return Act("refused", why, candidate)
    if abandoned:
        return _resolve_open_claim(git, repo, asked, candidate, release, settle)
    if claimed is False:
        return Act("refused", "already_claimed", candidate)
    if claimed is not True:
        return Act("refused", "claim_failed", candidate)

    push_started = False

    def watched(cwd: Path, *args: str) -> tuple[int, str]:
        nonlocal push_started
        if args[0] != "push":
            return git(cwd, *args)
        # push_main peels a tag sha to its commit; only the claimed sha itself may go out, to the claim's remote.
        if asked is None or args[1:] != push_args(asked, candidate):
            raise NothingSent("the push is not for the claimed sha")
        before, push_started = push_started, True
        try:
            return git(cwd, *args)
        except NothingSent:
            push_started = before
            raise

    try:
        verdict = push_main(watched, repo, remote, candidate, approval_name, approval,
                            author_lane, ci_state, now, facts)
    except Exception as exc:  # noqa: BLE001 - push_main promises not to; keep the claim if it does
        return Act("unknown", "push_main raised " + type(exc).__name__, candidate)
    if push_started and verdict == Verdict("pushed", verdict.reason, candidate):
        return _pushed(settle, verdict.reason, candidate)
    # A failed push does not prove the remote stayed put: keep the claim.
    if push_started or verdict.status not in ("refused", "blocked"):
        return Act("unknown", verdict.reason, candidate)
    try:
        _release(release, candidate)
    except Exception:  # noqa: BLE001 - the sha stays claimed; a person looks
        return Act("refused", "release_failed: " + verdict.reason, candidate)
    return Act("refused", verdict.reason, candidate)
