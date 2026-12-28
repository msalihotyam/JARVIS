"""N6ACTPUSH1: one two-key push per sha to a local temp remote; no test here reaches the pinned address."""

from __future__ import annotations

import ctypes
import hashlib
import itertools
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from jarvis import n6_act_push as m, trusted_exec
from jarvis.n6_act_push import Act, act, pinned_git, temp_git
from jarvis.n6_ffrehearse import GitUnavailable, sandbox_git
from jarvis.n6_pushgate import Verdict
from jarvis.n6_takeover import Takeover, is_taken_over

ROOT = Path(__file__).resolve().parents[1]
HANG = 60.0  # hang guard only, never a measure
SHA = "a" * 40
LOCAL = Path("C:/r.git" if os.name == "nt" else "/r.git")  # a remote no call here ever reaches


def link_dir(link: Path, target: Path) -> None:
    if os.name == "nt":
        import _winapi  # junction: no symlink privilege needed

        _winapi.CreateJunction(str(target), str(link))  # type: ignore[attr-defined]
    else:
        os.symlink(target, link, target_is_directory=True)


class Claims:
    """In-memory store with the contract's one-step claim. A claim's owner has ended unless it is in ``alive``."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.held: set[str] = set()
        self.remotes: dict[str, object] = {}
        self.released: list[str] = []
        self.alive: set[str] = set()
        self.done: set[str] = set()
        self.adopted: list[tuple[str, str]] = []

    def claim(self, sha: str, remote: object = None) -> object:
        with self.lock:
            if sha in self.held:
                return False
            self.held.add(sha)
            self.remotes[sha] = remote
            return True

    def remote_of(self, sha: str) -> object:
        with self.lock:
            return self.remotes.get(sha)

    def release(self, sha: str) -> None:
        with self.lock:
            self.released.append(sha)
            self.held.remove(sha)
            self.remotes.pop(sha, None)

    def adopt(self, sha: str, remote: str) -> object:
        with self.lock:
            if sha not in self.held or sha in self.alive or self.remotes.get(sha) != remote:
                return False
            self.adopted.append((sha, remote))
            return True

    def settle(self, sha: str) -> None:
        with self.lock:
            self.done.add(sha)

    def settled(self, sha: str) -> object:
        with self.lock:
            return sha in self.done


class Rec:
    """Records every argv and can run a hook before a call."""

    def __init__(self, git: Any, hook: Callable[[tuple[str, ...]], None] | None = None) -> None:
        self.git, self.hook = git, hook
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, cwd: Path, *args: str) -> tuple[int, str]:
        self.calls.append(args)
        if self.hook:
            self.hook(args)
        return self.git(cwd, *args)

    def pushes(self) -> list[tuple[str, ...]]:
        return [c for c in self.calls if c[0] == "push"]


class WatchedLock:
    """Stands in for the module lock: says who had to wait for it, and logs each hold."""

    def __init__(self) -> None:
        self.lock, self.moved = threading.Lock(), threading.Event()
        self.waits, self.log = 0, list[str]()

    def __enter__(self) -> None:
        if not self.lock.acquire(blocking=False):
            self.waits += 1
            self.moved.set()
            if not self.lock.acquire(timeout=HANG):
                raise TimeoutError("the lock was never free")
        self.log.append("lock")

    def __exit__(self, *exc: object) -> None:
        self.log.append("unlock")
        self.lock.release()


class Marks(set[str]):
    """Stands in for the marks of this process and logs each change."""

    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self.log = log

    def add(self, sha: str) -> None:
        self.log.append("mark")
        super().add(sha)

    def discard(self, sha: str) -> None:
        self.log.append("unmark")
        super().discard(sha)


class RepoCase(unittest.TestCase):
    """A bare remote and a work repository in ``root``; ``outside`` is a sibling folder."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root, self.outside = self.tmp / "root", self.tmp / "outside"
        self.root.mkdir()
        self.outside.mkdir()
        self.g = sandbox_git(self.root)
        self.remote, self.work = self.root / "remote.git", self.root / "work"
        self.work.mkdir()
        self.bare(self.remote)
        self.git("init", "-q", "-b", "main")
        (self.work / "jarvis").mkdir()
        self.base = self.commit("jarvis/memory.py", "x = 1\nSCHEMA_VERSION = 10\n", pack=False)
        self.git("push", "-q", str(self.remote), "main:refs/heads/main")
        self.pack(self.remote)
        self.git("checkout", "-q", "-b", "cand")
        self.sha = self.commit("b.txt", "b\n")
        self.claims = Claims()
        self.rec = Rec(temp_git(self.root))
        fresh = mock.patch.object(m, "_OURS", set())
        fresh.start()
        self.addCleanup(fresh.stop)

    def git(self, *args: str, cwd: Path | None = None) -> str:
        rc, out = self.g(cwd or self.work, *args)
        self.assertEqual(rc, 0, args)
        return out

    def bare(self, path: Path) -> None:
        self.git("init", "-q", "--bare", "-b", "main", str(path), cwd=self.root)

    def seeded(self, path: Path) -> Path:
        """A bare repository a push of the candidate would really land in."""
        self.bare(path)
        self.git("push", "-q", str(path), f"{self.base}:refs/heads/main")
        if path.is_relative_to(self.root):
            self.pack(path)
        return path

    def pack(self, place: Path | None = None) -> None:
        """Leave no loose object, as in a --no-local clone: the runner takes no other source."""
        place = place or self.work
        self.git("repack", "-adkq", cwd=place)
        objects = (place / ".git" if (place / ".git").exists() else place) / "objects"
        self.assertLessEqual({p.name for p in objects.iterdir()}, {"pack", "info"})

    def hooked(self, remote: Path, folder: Path) -> Callable[[], set[str]]:
        """Put every receiving-side hook in ``folder``, prove that a plain push runs them, and say which ran since."""
        names = ("pre-receive", "update", "post-receive", "post-update", "reference-transaction")
        marks = self.outside / f"marks-{remote.name}"
        marks.mkdir()
        folder.mkdir(exist_ok=True)
        for name in names:
            line = f"echo x >> {shlex.quote((marks / name).as_posix())}"
            (folder / name).write_text(f"#!/bin/sh\n{line}\n", encoding="utf-8", newline="\n")
            (folder / name).chmod(0o755)

        def ran() -> set[str]:
            return {path.name for path in marks.iterdir()}

        self.git("push", "-q", str(remote), f"{self.base}:refs/heads/control")
        self.assertEqual(ran(), set(names))
        for path in marks.iterdir():
            path.unlink()
        return ran

    def refused_everywhere(self, place: Path, reason: str) -> None:
        """The runner refuses ``place`` as the remote of every call that takes one and as the local repository."""
        run, spec = temp_git(self.root), f"{self.sha}:refs/heads/main"
        for cwd, args in ((self.work, ("ls-remote", str(place), "refs/heads/main")),
                          (self.work, ("fetch", "--no-tags", str(place), "refs/heads/main")),
                          (self.work, ("push", str(place), spec)), (place, ("push", str(self.remote), spec))):
            with self.subTest(place=place.name, args=args), self.assertRaisesRegex(GitUnavailable, reason):
                run(cwd, *args)
        self.assertEqual(self.remote_main(), self.base)

    def commit(self, rel: str, text: str, pack: bool = True) -> str:
        (self.work / rel).write_text(text, encoding="utf-8", newline="\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", rel)
        if pack:
            self.pack()
        return self.git("rev-parse", "HEAD")

    def remote_main(self) -> str:
        return self.git("rev-parse", "refs/heads/main", cwd=self.remote)

    def key(self) -> tuple[str, bytes]:
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.ct() + 60))
        head = f"KEY1 v1 sha={self.sha} ci=ci/x lane=REVIEW1 by=conveyor checks=tests,lint at={at}"
        return f"push-{self.sha}-x", head.encode("ascii") + b"\nbody\n"

    def ct(self) -> int:
        return int(self.git("show", "-s", "--format=%ct", self.sha))

    def act(self, **over: Any) -> Act:
        name, record = self.key()
        now = self.ct() + 120
        args: dict[str, Any] = {
            "candidate": self.sha, "taken_over": lambda group: group == "R19R20", "claims": self.claims,
            "git": self.rec, "repo": self.work, "remote": self.remote, "approval_name": name,
            "approval": record, "author_lane": "AUTHOR1", "ci_state": lambda sha, ci: "success",
            "now": lambda: now, "facts": self.facts(), **over}
        return act(**args)

    def facts(self, **kw: object) -> dict[str, object]:
        """What the conveyor would hand over for this candidate now."""
        return {"train_start": self.remote_main(), "pause": False, "breaker": False,
                "ci_scope": "alone", "ci_branch": "ci/x", **kw}

    def refused_and_free(self, got: Act, reason: str) -> None:
        """Refused for exactly this reason, nothing pushed, and the sha can be tried again."""
        self.assertEqual(got, Act("refused", reason, self.sha))
        self.assertEqual(self.rec.pushes(), [])
        self.assertEqual(self.remote_main(), self.base)
        self.assertEqual((self.claims.held, self.claims.released), (set(), [self.sha]))


class NegativeTests(RepoCase):
    def test_neg_not_taken_over_does_nothing(self) -> None:
        asked: list[str] = []

        def raises(group: str) -> object:
            asked.append(group)
            raise OSError("record")

        real = is_taken_over("R19R20", self.tmp / "none", self.tmp / "none.json")
        # The real check's result object is truthy when on; only an exact True counts.
        for answer in (False, None, 1, "yes", Takeover(True, "ok"), real, real.on):
            with self.subTest(answer=answer):
                self.assertEqual(self.act(taken_over=lambda g, a=answer: a), Act("nothing", "not_taken_over"))
        self.assertEqual(self.act(taken_over=raises), Act("refused", "takeover_check_error"))
        self.assertEqual(asked, ["R19R20"])
        self.assertEqual((self.rec.calls, self.claims.held, self.claims.released), ([], set(), []))

    def test_neg_one_key_refused(self) -> None:
        self.refused_and_free(self.act(approval=None), "key 1 missing")

    def test_neg_annotated_tag_as_candidate_is_refused_and_free(self) -> None:
        self.git("tag", "-a", "v1", "-m", "v1", self.sha)
        self.pack()
        tag = self.git("rev-parse", "refs/tags/v1")
        self.assertEqual(self.act(candidate=tag), Act("refused", "push outcome unknown: NothingSent", tag))
        self.assertEqual((self.rec.pushes(), self.remote_main()), ([], self.base))
        self.assertEqual((self.claims.held, self.claims.released), (set(), [tag]))
        self.assertEqual(self.act().outcome, "pushed")

    def test_neg_non_ff_refused(self) -> None:
        self.git("checkout", "-q", "main")
        self.base = self.commit("c.txt", "c\n")
        self.git("push", "-q", str(self.remote), "main:refs/heads/main")
        self.refused_and_free(self.act(), "not a fast-forward of remote main")

    def test_neg_red_ci_refused(self) -> None:
        self.refused_and_free(self.act(ci_state=lambda sha, ci: "failure"), "CI is not success for this sha")

    def test_neg_network_remote_still_refused(self) -> None:
        for remote, reason in (
                (Path("//server/share/r.git"), "network remote refused"),
                (Path("origin"), "repo and remote must be absolute local paths; a named remote is refused")):
            with self.subTest(remote=remote):
                self.claims = Claims()
                self.refused_and_free(self.act(remote=remote), reason)
        self.assertEqual(self.rec.calls, [])

    def test_neg_force_argument_never_built(self) -> None:
        self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(self.rec.pushes(), [("push", str(self.remote), f"{self.sha}:refs/heads/main")])
        remote, spec, run = str(self.remote), f"{self.sha}:refs/heads/main", temp_git(self.root)
        with mock.patch.object(m, "_spawn_owned") as spawn:
            for args in ((), ("push", "--force", remote, spec), ("push", "-f", remote, spec),
                         ("push", remote, "+" + spec), ("push", remote, spec, "--force"),
                         ("push", remote, f"{self.sha}:refs/heads/other"), ("push", remote, ":refs/heads/main"),
                         ("push", remote, spec + "\n"), ("push", remote), ("update-ref", "refs/heads/main", self.sha),
                         ("fetch", "--no-tags", remote, "+refs/heads/main:refs/heads/main"),
                         ("ls-remote", remote), ("ls-remote", remote, "refs/heads/other"),
                         ("ls-remote", "--heads", remote, "refs/heads/main"),
                         ("-c", "x=y", "push", remote, spec), ("push", self.remote, spec)):
                with self.subTest(args=args), self.assertRaisesRegex(GitUnavailable, "not a push_main git call"):
                    run(self.work, *args)
        spawn.assert_not_called()
        # As many arguments as a real call, with an option in the remote's place.
        for args in (("push", "--force", spec), ("push", "--mirror", spec),
                     ("ls-remote", "--upload-pack=x", "refs/heads/main"),
                     ("fetch", "--no-tags", "--upload-pack=x", "refs/heads/main")):
            with self.subTest(args=args):
                self.assertFalse(m._shape_ok(args))

    def test_neg_second_push_for_sha_refused(self) -> None:
        self.assertEqual(self.act().outcome, "pushed")
        before = len(self.rec.calls)
        self.assertEqual(self.act(), Act("refused", "already_claimed", self.sha))
        self.assertEqual(len(self.rec.calls), before)

    def test_neg_second_caller_during_the_first_is_refused(self) -> None:
        inner: list[Act] = []

        def hook(args: tuple[str, ...]) -> None:
            if args[0] in ("fetch", "push"):  # between the claim and the push, and in the push
                worker = threading.Thread(target=lambda: inner.append(self.act(git=other)))
                worker.start()
                worker.join(HANG)

        other = Rec(temp_git(self.root))
        self.rec.hook = hook
        self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(inner, [Act("refused", "already_claimed", self.sha)] * 2)
        self.assertEqual((other.calls, len(self.rec.pushes())), ([], 1))

    def test_neg_push_refused_by_the_remote_keeps_the_claim(self) -> None:
        (self.remote / "refs" / "heads" / "main.lock").write_bytes(b"")
        self.assertEqual(self.act(), Act("unknown", "push refused by the remote", self.sha))
        self.assertEqual(self.remote_main(), self.base)
        self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))

    def test_neg_push_that_raises_after_it_landed_keeps_the_claim(self) -> None:
        run = temp_git(self.root)

        def lost(cwd: Path, *args: str) -> tuple[int, str]:
            answer = run(cwd, *args)
            if args[0] == "push":
                raise GitUnavailable("lost")
            return answer

        self.assertEqual(self.act(git=lost), Act("unknown", "push outcome unknown: GitUnavailable", self.sha))
        self.assertEqual(self.remote_main(), self.sha)
        self.assertEqual(self.act(), Act("refused", "already_claimed", self.sha))

    def test_neg_runner_refuses_a_path_outside_the_root(self) -> None:
        other = self.outside / "r.git"
        self.bare(other)
        for cwd, remote in ((self.work, other), (other, self.remote)):
            with self.subTest(cwd=cwd), self.assertRaisesRegex(GitUnavailable, "^path is outside the temp root"):
                temp_git(self.root)(cwd, "push", str(remote), f"{self.sha}:refs/heads/main")
        self.refused_and_free(self.act(remote=other), "gate error: GitUnavailable")

    def test_neg_runner_refuses_a_folder_that_points_outside(self) -> None:
        other, link = self.outside / "r.git", self.root / "link"
        self.bare(other)
        link.mkdir()
        (link / ".git").write_text(f"gitdir: {other.as_posix()}\n", encoding="utf-8")
        with self.assertRaisesRegex(GitUnavailable, "^repository is outside the temp root"):
            temp_git(self.root)(self.work, "push", str(link), f"{self.sha}:refs/heads/main")
        self.refused_and_free(self.act(remote=link), "gate error: GitUnavailable")

    def test_neg_runner_refuses_config_that_redirects_the_remote(self) -> None:
        other = self.outside / "r.git"
        self.bare(other)
        for key, value in (("url.evil.insteadOf", str(self.remote)),
                           (f"remote.{self.remote.as_posix()}.url", str(other)),
                           (f"remote.{self.remote}.url", str(other)),
                           ("url.evil.pushInsteadOf", str(self.remote)),
                           ("core.worktree", str(self.outside))):
            with self.subTest(key=key):
                self.git("config", key, value)
                self.claims = Claims()
                with self.assertRaisesRegex(GitUnavailable, "config redirects a remote"):
                    temp_git(self.root)(self.work, "push", str(self.remote), f"{self.sha}:refs/heads/main")
                self.refused_and_free(self.act(), "gate error: GitUnavailable")
                self.git("config", "--unset", key)

    def test_neg_plain_folder_beside_a_git_junction_to_outside(self) -> None:
        other = self.seeded(self.outside / "r.git")
        plain = self.work / "plain"  # inside a repository, so an upward search finds that one
        plain.mkdir()
        self.refused_everywhere(plain, "^repository is outside the temp root")  # no sibling yet
        link_dir(self.work / "plain.git", other)  # git tries <path>.git when <path> is no repository
        self.refused_everywhere(plain, "^repository is outside the temp root")
        self.refused_and_free(self.act(remote=plain), "gate error: GitUnavailable")
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=other), self.base)

    def test_neg_folder_that_names_another_repository_under_the_root(self) -> None:
        other = self.seeded(self.root / "other.git")
        gitfile, common = self.root / "gitfile", self.seeded(self.root / "common.git")
        gitfile.mkdir()
        (gitfile / ".git").write_text(f"gitdir: {other.as_posix()}\n", encoding="utf-8")
        (common / "commondir").write_text(f"{other.as_posix()}\n", encoding="utf-8")
        for place in (gitfile, common):
            self.refused_everywhere(place, "^repository is outside the temp root")

    def test_neg_second_git_entry_inside_the_git_directory(self) -> None:
        other, place = self.seeded(self.outside / "r.git"), self.root / "nested"
        place.mkdir()
        self.seeded(place / ".git")
        (place / ".git" / ".git").write_text(f"gitdir: {other.as_posix()}\n", encoding="utf-8")
        self.refused_everywhere(place, "^repository names a second repository or history")
        self.refused_everywhere(place / ".git", "^repository is outside the temp root")

    def test_neg_link_anywhere_in_the_git_directory(self) -> None:
        linked = self.root / "linked"
        linked.mkdir()
        link_dir(linked / ".git", self.seeded(self.outside / "r.git"))
        self.refused_everywhere(linked, "^the .git entry leads to another place")
        for i, rel in enumerate(("refs", "refs/heads", "objects", "objects/pack", "objects/ab")):
            place, target = self.seeded(self.root / f"l{i}.git"), self.outside / f"t{i}"
            if (place / rel).exists():
                (place / rel).rename(target)
            else:
                target.mkdir()
            link_dir(place / rel, target)
            self.refused_everywhere(place, "^repository holds a link$")

    def test_neg_symbolic_link_to_a_file(self) -> None:
        target = self.outside / "s"
        target.write_text("", encoding="utf-8")
        for name, rel in (("s.git", "FETCH_HEAD"), ("o.git", "objects/pack/x")):  # beside and among object files
            place = self.seeded(self.root / name)
            try:
                os.symlink(target, place / rel)
            except OSError:
                self.skipTest("no right to make a symbolic link here")
            self.refused_everywhere(place, "^repository holds a link$")

    def test_neg_link_the_listing_does_not_show(self) -> None:
        # NTFS refreshes the listing only for the name a change went through.
        place, other = self.seeded(self.root / "n.git"), self.outside / "other-name"
        other.write_text("", encoding="utf-8")
        os.link(other, place / "FETCH_HEAD")
        api = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
        api.CreateFileW.restype = ctypes.c_void_p
        handle = ctypes.c_void_p(api.CreateFileW(str(other), 0x40000000, 7, None, 3, 0x02200000, None))
        data = bytes.fromhex("1d0000a0" "0500" "0000" "02000000" "78")  # a WSL symbolic link to "x"
        done = api.DeviceIoControl(handle, 0x900A4, data, len(data), None, 0, ctypes.byref(ctypes.c_ulong()), None)
        error = ctypes.get_last_error()  # type: ignore[attr-defined]
        api.CloseHandle(handle)
        self.assertTrue(done, error)
        other.unlink()
        with os.scandir(place) as entries:
            listed = next(e for e in entries if e.name == "FETCH_HEAD")
        self.assertEqual(0, listed.stat(follow_symlinks=False).st_reparse_tag)
        self.refused_everywhere(place, "^repository holds a link$")

    def test_neg_hard_link_shares_a_file_git_writes(self) -> None:
        for rel in ("FETCH_HEAD", "logs/refs/heads/main"):
            place, target = self.seeded(self.root / f"{rel[:4]}.git"), self.outside / rel[:4]
            target.write_text("", encoding="utf-8")
            (place / rel).parent.mkdir(parents=True, exist_ok=True)
            os.link(target, place / rel)
            self.refused_everywhere(place, "^repository holds a link$")

    def test_neg_folder_that_cannot_be_listed(self) -> None:
        place, real = self.seeded(self.root / "u.git"), os.scandir

        def denied(path: Any) -> Any:
            if Path(path) == place / "objects" / "info":
                raise PermissionError("denied")
            return real(path)

        with mock.patch.object(os, "scandir", denied):
            self.refused_everywhere(place, "^PermissionError")

    def test_neg_name_that_is_equal_only_without_case(self) -> None:
        root, twin = self.tmp / "kk", self.tmp / "\u212ak"  # Kelvin sign: lower() is k, but another folder
        root.mkdir()
        twin.mkdir()
        self.bare(twin / "r.git")
        with self.assertRaisesRegex(GitUnavailable, "^path is outside the temp root"):
            m._git_dir(root, twin / "r.git")

    def test_neg_objects_or_history_from_another_place(self) -> None:
        for i, rel in enumerate(("objects/info/alternates", "info/grafts")):
            place = self.seeded(self.root / f"h{i}.git")
            (place / rel).parent.mkdir(parents=True, exist_ok=True)
            (place / rel).write_text("", encoding="utf-8")
            self.refused_everywhere(place, "^repository names a second repository or history")

    def test_neg_graft_does_not_fake_a_fast_forward(self) -> None:
        self.git("checkout", "-q", "main")
        self.base = self.commit("c.txt", "c\n")
        self.git("push", "-q", str(self.remote), "main:refs/heads/main")
        grafts = self.work / ".git" / "info" / "grafts"
        grafts.parent.mkdir(exist_ok=True)
        grafts.write_text(f"{self.sha} {self.base}\n", encoding="utf-8", newline="\n")
        self.refused_and_free(self.act(), "gate error: GitUnavailable")

    def test_neg_forged_commit_graph_does_not_fake_a_fast_forward(self) -> None:
        self.git("checkout", "-q", "main")
        self.base = self.commit("c.txt", "c\n")
        self.git("push", "-q", str(self.remote), "main:refs/heads/main")
        self.git("-c", "commitGraph.generationVersion=1", "commit-graph", "write", "--reachable")
        graph = self.work / ".git" / "objects" / "info" / "commit-graph"
        data = bytearray(graph.read_bytes())
        chunks = {bytes(data[i:i + 4]): struct.unpack_from(">Q", data, i + 4)[0]
                  for i in range(8, 8 + 12 * data[6], 12)}
        ids = [data[i:i + 20].hex() for i in range(chunks[b"OIDL"], chunks[b"CDAT"], 20)]
        row = chunks[b"CDAT"] + 36 * ids.index(self.sha) + 20
        struct.pack_into(">I", data, row, ids.index(self.base))  # first parent
        struct.pack_into(">I", data, row + 8, 3 << 2 | data[row + 11] & 3)  # one generation above it
        graph.chmod(0o666)
        graph.write_bytes(data)
        self.git("merge-base", "--is-ancestor", self.base, self.sha)  # plain git believes the graph
        at = self.work / ".git"
        ask = (f"--git-dir={at}", "merge-base", "--is-ancestor", self.base, self.sha)
        self.assertEqual(m._spawn(self.root, at, ask)[0], 1)  # the pin alone already does not
        for _form in ("one file", "a chain in a folder"):
            with self.assertRaisesRegex(GitUnavailable, "^the source holds a commit-graph$"):
                temp_git(self.root)(self.work, "ls-tree", "-r", "-z", self.sha)
            self.claims = Claims()
            self.refused_and_free(self.act(), "gate error: GitUnavailable")
            if graph.exists():
                graph.unlink()
                graph.with_name("commit-graphs").mkdir()

    def test_neg_config_key_outside_the_closed_list(self) -> None:
        for i, (key, value) in enumerate((
                ("receive.denyCurrentBranch", "updateInstead"), ("fetch.bundleURI", str(self.outside / "b")),
                ("remote.origin.promisor", "true"), ("extensions.partialClone", "origin"),
                ("include.path", str(self.outside / "c")), ("extensions.worktreeConfig", "true"),
                ("core.hooksPath", str(self.outside)), ("remote.a/b.fetch", "x"), ("remote.origin.pushurl", "x"),
                ("receive.hideRefs", "refs/heads/main"))):
            place = self.seeded(self.root / f"c{i}.git")
            self.git("config", key, value, cwd=place)
            self.refused_everywhere(place, "^repository config redirects a remote")

    def test_neg_remote_does_not_write_a_linked_work_tree_outside(self) -> None:
        tree = self.outside / "tree"
        self.git("worktree", "add", "-q", str(tree), "main", cwd=self.remote)
        self.git("config", "receive.denyCurrentBranch", "updateInstead", cwd=self.remote)
        self.refused_and_free(self.act(), "gate error: GitUnavailable")
        self.assertFalse((tree / "b.txt").exists())

    def test_neg_ref_storage_that_names_another_place(self) -> None:
        store, place = self.outside / "store", self.seeded(self.root / "s.git")
        store.mkdir()
        (place / "refs").rename(store / "refs")
        (place / "refs").mkdir()
        with (place / "config").open("a", encoding="utf-8") as config:
            config.write("[core]\n\trepositoryformatversion = 1\n"
                         f"[extensions]\n\trefStorage = files://{store.as_posix()}\n")
        self.refused_everywhere(place, "^repository config redirects a remote")

    def test_neg_subfolder_is_not_the_repository(self) -> None:
        with self.assertRaisesRegex(GitUnavailable, "^repository is outside the temp root"):
            temp_git(self.root)(self.work / "jarvis", "ls-tree", "-r", "-z", self.sha)

    def test_neg_failed_probe_is_not_an_answer(self) -> None:
        good = (0, str(self.work / ".git"))
        for answers, reason in (([(2, "")], "config redirects a remote"),
                                ([(0, ""), (128, good[1])], "repository is outside"),
                                ([(0, ""), (0, str(self.remote))], "repository is outside")):
            with self.subTest(reason=reason), mock.patch.object(m, "_spawn", side_effect=[*answers, good]), \
                    self.assertRaisesRegex(GitUnavailable, reason):
                temp_git(self.root)(self.work, "ls-tree", "-r", "-z", self.sha)

    def test_neg_root_that_overlaps_the_running_checkout(self) -> None:
        for running in (self.work, self.tmp):  # the checkout inside the root, the root inside the checkout
            with self.subTest(running=running), mock.patch.object(m, "_RUNNING_REPO", running), \
                    self.assertRaisesRegex(GitUnavailable, "overlaps the running checkout"):
                temp_git(self.root)(self.work, "ls-tree", "-r", "-z", self.sha)

    def test_neg_replace_ref_does_not_hide_a_forbidden_diff(self) -> None:
        clean = self.sha
        self.git("checkout", "-q", "-b", "dirty", "main")
        self.sha = self.commit("uv.lock", "x\n")
        self.git("replace", self.sha, clean)
        got = self.act()
        self.assertRegex(got.reason, r"^path check: .*uv\.lock")
        self.refused_and_free(got, got.reason)

    def test_neg_output_over_the_cap_is_not_an_answer(self) -> None:
        args = ("ls-tree", "-r", "-z", self.sha)
        size = len(m._spawn(self.root, self.work, args)[1].encode())
        with mock.patch.object(m, "_CAP", size):
            self.assertEqual(m._spawn(self.root, self.work, args)[0], 0)
        with mock.patch.object(m, "_CAP", size - 1), self.assertRaisesRegex(GitUnavailable, "over the cap"):
            m._spawn(self.root, self.work, args)

    def test_neg_timeout_kills_the_process_and_is_typed(self) -> None:
        real, started = m._spawn_owned, []

        def sleeper(argv: list[str], env: dict[str, str], cwd: Path) -> Any:
            popen, job = real([sys.executable, "-c", "import time; time.sleep(600)"], env, cwd)
            started.append(popen)
            bounded = mock.Mock(wraps=popen, stdout=popen.stdout, stderr=popen.stderr)
            # An unbounded wait fails here at once instead of hanging the suite.
            bounded.wait = lambda *, timeout: popen.wait(timeout)
            return bounded, job

        with mock.patch.object(m, "_spawn_owned", sleeper), mock.patch.object(m, "_TIMEOUT_S", 0.0), \
                self.assertRaisesRegex(GitUnavailable, "TimeoutExpired"):
            temp_git(self.root)(self.work, "ls-tree", "-r", "-z", self.sha)
        popen = started[0]
        self.addCleanup(popen.stderr.close)
        self.addCleanup(popen.stdout.close)
        self.addCleanup(popen.kill)  # first to run: a live child would block the closes
        self.assertIsNotNone(popen.wait(timeout=HANG))  # the child sleeps far longer: only the kill ends it
        self.assertEqual(len(started), 1)

    def test_neg_output_that_never_ends_is_not_an_answer(self) -> None:
        free = threading.Event()
        self.addCleanup(free.set)
        popen = mock.Mock(stdout=mock.Mock(read=lambda n: free.wait(HANG) and b""),
                          stderr=mock.Mock(read=lambda n: b""))
        popen.wait.return_value = 0
        with mock.patch.object(m, "_spawn_owned", return_value=(popen, 1)), \
                mock.patch.object(m, "owned_process"), mock.patch.object(m, "_REAP_S", 0.0), \
                self.assertRaisesRegex(GitUnavailable, "did not end"):
            m._spawn(self.root, self.work, ("ls-tree", "-r", "-z", self.sha))


class NothingToFindTests(RepoCase):
    """Git is left nothing to look for: a ref, a second folder, a link, an include."""

    def setUp(self) -> None:
        super().setUp()
        self.spec = f"{self.sha}:refs/heads/main"

    def spied(self, act_or_run: Callable[[], Any], fake: dict[str, tuple[int, str]] | None = None) -> list[Any]:
        """Every git call made by the callable as (arguments after --git-dir, result); ``fake`` answers a subcommand."""
        real, seen = m._spawn, []

        def spawn(root: Path, cwd: Path, args: tuple[str, ...]) -> tuple[int, str]:
            # ls-remote runs before and after the push; the plain name answers only the second one.
            early = args[1] == "ls-remote" and not any(a[0] == "push" for a, _got in seen)
            key = "ls-remote before" if early else args[1]
            got = fake[key] if fake and key in fake else real(root, cwd, args)
            seen.append((args[1:], got))
            return got

        with mock.patch.object(m, "_spawn", spawn):
            act_or_run()
        return seen

    def push(self, sha: str | None = None) -> tuple[int, str]:
        return temp_git(self.root)(self.work, "push", str(self.remote), f"{sha or self.sha}:refs/heads/main")

    def not_started(self, reason: str, sha: str | None = None, fake: dict[str, tuple[int, str]] | None = None) -> None:
        """The runner's push is refused for this reason, and git is never told to push."""
        def refused() -> None:
            with self.assertRaisesRegex(m.NothingSent, reason):
                self.push(sha)

        self.assertNotIn("push", [args[0] for args, _got in self.spied(refused, fake)])
        self.assertEqual(self.remote_main(), self.base)

    def other(self) -> str:
        """A second commit that is also a fast-forward of remote main."""
        self.git("checkout", "-q", "-b", "other", "main")
        got = self.commit("o.txt", "o\n")
        self.git("checkout", "-q", "cand")
        return got

    def test_neg_ref_named_like_a_commit_id(self) -> None:
        other = self.other()
        for ref in (f"refs/heads/{self.sha}", f"refs/tags/{self.sha}", f"refs/heads/{self.sha.upper()}",
                    f"refs/heads/x/{self.sha}", f"refs/{self.sha}/x", f"refs/heads/{SHA}"):
            with self.subTest(ref=ref):
                self.git("update-ref", ref, other)
                self.not_started("a ref is named like a commit id")
                self.git("update-ref", "-d", ref)
        self.git("update-ref", f"refs/heads/{self.sha}", other)
        self.assertEqual(self.act(), Act("refused", "push outcome unknown: NothingSent", self.sha))
        self.assertEqual((self.remote_main(), self.claims.held, self.claims.released), (self.base, set(), [self.sha]))
        self.git("update-ref", "-d", f"refs/heads/{self.sha}")
        self.assertEqual(self.act().outcome, "pushed")

    def test_neg_ref_list_git_could_not_give(self) -> None:
        self.not_started("a ref is named like a commit id", fake={"for-each-ref": (1, "")})

    def test_ref_nobody_saw_does_not_win_over_the_commit(self) -> None:
        self.git("update-ref", f"refs/heads/{self.sha}", self.other())
        self.spied(self.push, {"for-each-ref": (0, "")})
        self.assertEqual(self.remote_main(), self.sha)

    def test_ref_file_named_like_the_whole_expression_does_not_win(self) -> None:
        other, name = self.other(), f"refs/heads/{self.sha}^{{commit}}"
        (self.work / ".git" / name).write_text(other + "\n", encoding="ascii", newline="\n")
        (self.work / ".git" / "packed-refs").write_text(f"{other} {name}\n", encoding="ascii", newline="\n")
        self.push()
        self.assertEqual(self.remote_main(), self.sha)

    def test_neg_id_that_is_not_a_commit(self) -> None:
        self.git("tag", "-a", "v1", "-m", "v1", self.sha)
        self.pack()
        for sha in (self.git("rev-parse", "refs/tags/v1"), self.git("rev-parse", f"{self.sha}^{{tree}}"), SHA):
            with self.subTest(sha=sha):
                self.not_started("the approved sha is not a commit", sha)

    def test_neg_remote_that_does_not_show_the_commit_is_not_pushed(self) -> None:
        line = "\trefs/heads/main"
        for shown in ((0, self.base + line), (0, ""), (2, self.sha + line), (0, f"{self.sha}\trefs/heads/x/refs/heads/main"),
                      (0, self.sha + line + "2"), (0, "0" + self.sha + line),
                      (0, f"{self.sha}{line}\n{self.base}\trefs/heads/x{line[1:]}"),
                      (0, f"{self.base}\trefs/heads/refs/heads/main\n{self.sha}{line}")):
            with self.subTest(shown=shown), self.assertRaisesRegex(m.NotPushed, "does not show the approved commit"):
                self.spied(self.push, {"ls-remote": shown})
        self.claims = Claims()
        self.git("update-ref", "refs/heads/main", self.base, cwd=self.remote)
        got: list[Act] = []
        self.spied(lambda: got.append(self.act()), {"ls-remote": (0, "")})
        self.assertEqual(got, [Act("unknown", "push outcome unknown: NotPushed", self.sha)])
        self.assertEqual(self.claims.held, {self.sha})

    def test_neg_remote_without_main_is_never_pushed_to(self) -> None:
        # Without a refs/heads/main git takes the ref that ends in this name for it.
        self.git("update-ref", "refs/heads/refs/heads/main", self.base, cwd=self.remote)
        self.git("update-ref", "-d", "refs/heads/main", cwd=self.remote)
        got: list[Act] = []
        seen = self.spied(lambda: got.append(self.act()))
        self.assertEqual(got, [Act("refused", "push outcome unknown: NothingSent", self.sha)])
        self.assertNotIn("push", [args[0] for args, _got in seen])
        self.assertEqual((self.claims.held, self.claims.released), (set(), [self.sha]))
        self.assertEqual(self.git("for-each-ref", "--format=%(objectname) %(refname)", cwd=self.remote),
                         f"{self.base} refs/heads/refs/heads/main")

    def test_neg_other_ref_with_the_same_ending_never_moves(self) -> None:
        for ref in ("refs/heads/refs/heads/main", "refs/tags/refs/heads/main", "refs/heads/x/refs/heads/main",
                    "refs/x/refs/heads/main"):
            with self.subTest(ref=ref):
                self.git("update-ref", ref, self.base, cwd=self.remote)
                self.nothing_sent()
                self.git("update-ref", "-d", ref, cwd=self.remote)
        self.assertEqual(self.act().outcome, "pushed")

    def nothing_sent(self) -> None:
        """``act`` is refused at the look at the remote: git never pushes, no ref moves, the sha is free."""
        before, got = self.git("for-each-ref", cwd=self.remote), []
        self.claims = Claims()
        seen = self.spied(lambda: got.append(self.act()))
        self.assertEqual(got, [Act("refused", "push outcome unknown: NothingSent", self.sha)])
        self.assertNotIn("push", [args[0] for args, _got in seen])
        self.assertEqual((self.claims.held, self.claims.released), (set(), [self.sha]))
        self.assertEqual(self.git("for-each-ref", cwd=self.remote), before)

    def test_neg_hidden_main_does_not_send_the_push_to_another_ref(self) -> None:
        self.git("update-ref", "refs/heads/refs/heads/main", self.base, cwd=self.remote)
        self.git("config", "receive.hideRefs", "refs/heads/main", cwd=self.remote)
        self.refused_and_free(self.act(), "gate error: GitUnavailable")
        with self.assertRaises(m.NothingSent):  # without the config check too
            m._push(self.root, self.work / ".git", self.remote, self.sha, [])
        self.assertEqual(self.git("for-each-ref", "--format=%(objectname)", cwd=self.remote), f"{self.base}\n{self.base}")

    def test_neg_ref_that_is_main_in_another_case_never_moves(self) -> None:
        self.git("pack-refs", "--all", cwd=self.remote)
        self.git("update-ref", "refs/heads/MAIN", self.base, cwd=self.remote)
        self.nothing_sent()  # a loose MAIN beside a packed main
        self.git("pack-refs", "--all", cwd=self.remote)
        self.nothing_sent()  # both packed
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", cwd=self.remote), "refs/heads/MAIN\nrefs/heads/main")

    def test_neg_remote_with_a_ref_folder_renamed_by_hand_is_never_called_pushed(self) -> None:
        self.git("pack-refs", "--all", cwd=self.remote)
        heads = self.remote / "refs" / "heads"
        heads.rmdir()
        other = heads.with_name("HEADS") / "other"
        other.parent.mkdir()
        other.write_text(self.base + "\n", encoding="utf-8", newline="\n")
        self.assertEqual(self.act(), Act("unknown", "push outcome unknown: NotPushed", self.sha))
        self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))

    def test_neg_submodule_entry_git_is_told_to_ignore_is_still_seen(self) -> None:
        text = '[submodule "x"]\n\tpath = uv.lock\n\turl = ./x\n\tignore = all\n'

        def entry() -> None:
            self.git("update-index", "--add", "--cacheinfo", f"160000,{self.base},uv.lock")
            self.git("commit", "-q", "-m", "entry")
            self.sha = self.git("rev-parse", "HEAD")
            self.pack()

        def refused(where: str) -> None:
            with self.subTest(gitmodules=where):
                self.claims = Claims()
                self.refused_and_free(self.act(), "path check: uv.lock: symlink or submodule mode")

        entry()
        refused("nowhere")
        beside = self.work / ".git" / ".gitmodules"
        beside.write_text(text, encoding="utf-8", newline="\n")
        refused("in the git directory")
        beside.unlink()
        (self.work / ".gitmodules").write_text(text, encoding="utf-8", newline="\n")
        self.git("add", ".gitmodules")
        self.pack()
        refused("only staged")
        self.git("rm", "-q", "--cached", "uv.lock")
        self.git("checkout", "-q", "-b", "mod")
        self.git("commit", "-q", "-m", "mod")
        self.git("rm", "-q", "--cached", ".gitmodules")
        self.pack()
        refused("on the branch that is HEAD")
        (self.work / ".gitmodules").unlink()
        self.git("checkout", "-q", "-f", "main")
        self.base = self.commit(".gitmodules", text)
        self.git("push", "-q", str(self.remote), "main:refs/heads/main")
        self.pack(self.remote)
        self.git("checkout", "-q", "-b", "cand2")
        entry()
        refused("on remote main already")

    def test_neg_step_that_fails_before_the_push_frees_the_sha(self) -> None:
        steps = [args[0] for args, _got in self.spied(self.push)]
        at, real = steps.index("push"), m._spawn
        self.assertEqual(steps[at:], ["push", "ls-remote"])
        self.assertIn("verify-pack", steps[:at])
        failures = (subprocess.TimeoutExpired("git", 60), OSError("no start"), GitUnavailable("git output over the cap"))

        def failing(number: int, answer: tuple[int, str] | None) -> Callable[..., tuple[int, str]]:
            count = iter(range(len(steps)))

            def spawn(root: Path, cwd: Path, args: tuple[str, ...]) -> tuple[int, str]:
                if next(count) != number:
                    return real(root, cwd, args)
                if answer is None:
                    raise failures[number % 3]
                return answer

            return spawn

        for number, step in enumerate(steps):
            for answer in (None, (128, ""))[:2 if number < at else 1]:
                self.git("update-ref", "refs/heads/main", self.base, cwd=self.remote)
                with self.subTest(number=number, step=step, answer=answer), \
                        mock.patch.object(m, "_spawn", failing(number, answer)), self.assertRaises(GitUnavailable) as caught:
                    self.push()
                self.assertIs(type(caught.exception), m.NothingSent if number < at else GitUnavailable, (number, step))
                self.assertEqual(self.remote_main(), self.sha if number > at else self.base)

        def stop(name: str) -> Callable[..., tuple[int, str]]:
            def spawn(root: Path, cwd: Path, args: tuple[str, ...]) -> tuple[int, str]:
                if args[1] == name:
                    raise failures[0]
                return real(root, cwd, args)

            return spawn

        self.git("update-ref", "refs/heads/main", self.base, cwd=self.remote)
        for name, want, held in (("ls-remote", Act("refused", "push outcome unknown: NothingSent", self.sha), set()),
                                 ("push", Act("unknown", "push outcome unknown: GitUnavailable", self.sha), {self.sha})):
            self.claims = Claims()
            with mock.patch.object(m, "_spawn", stop(name)):
                self.assertEqual(self.act(), want)
            self.assertEqual((self.claims.held, self.remote_main()), (held, self.base))

    def test_neg_push_process_that_was_never_created_frees_the_sha(self) -> None:
        popen, owned = subprocess.Popen, m._spawn_owned

        def not_created(argv: list[str], *args: Any, **kwargs: Any) -> subprocess.Popen:
            if "push" in argv:
                raise FileNotFoundError("no such program")
            return popen(argv, *args, **kwargs)

        def created_then_failed(argv: list[str], env: dict[str, str], cwd: Path) -> tuple[subprocess.Popen, int]:
            if "push" not in argv:
                return owned(argv, env, cwd)
            with mock.patch.object(m.owned_process, "_assign_to_job", return_value=False) as assign:
                try:
                    return owned(argv, env, cwd)
                finally:
                    assign.assert_called_once()

        with mock.patch.object(subprocess, "Popen", not_created):
            self.assertEqual(self.act(), Act("refused", "push outcome unknown: NothingSent", self.sha))
        self.assertEqual((self.claims.held, self.claims.released, self.remote_main()), (set(), [self.sha], self.base))
        with mock.patch.object(m, "_spawn_owned", created_then_failed):
            self.assertEqual(self.act(), Act("unknown", "push outcome unknown: GitUnavailable", self.sha))
        self.assertEqual((self.claims.held, self.claims.released, self.remote_main()), ({self.sha}, [self.sha], self.base))
        self.claims = Claims()
        self.assertEqual(self.act().outcome, "pushed")

    def test_neg_remote_that_does_not_show_main_gets_no_push(self) -> None:
        line = "\trefs/heads/main"
        for shown in ((0, ""), (2, self.base + line), (0, f"{self.base}\trefs/heads/x/refs/heads/main"),
                      (0, self.base + line + "2"), (0, "0" + self.base + line),
                      (0, f"{self.base}{line}\n{self.base}{line}"), (0, f"\n{self.base}{line}"),
                      (0, f"{self.base}{line}\n{self.base}\trefs/heads/x/refs/heads/main"),
                      (0, f"{self.base}\trefs/heads/refs/heads/main\n{self.base}{line}")):
            with self.subTest(shown=shown):
                self.not_started("^remote does not show refs/heads/main and no other ref with that ending$",
                                 fake={"ls-remote before": shown})

    def test_neg_remote_main_that_is_a_symbolic_ref(self) -> None:
        transfers = (("fetch", "--no-tags", str(self.remote), "refs/heads/main"), ("push", str(self.remote), self.spec))

        def refused() -> None:
            for args in transfers:
                with self.assertRaisesRegex(GitUnavailable, "remote main is a symbolic ref"):
                    temp_git(self.root)(self.work, *args)

        self.spied(refused, {"symbolic-ref": (128, "")})  # no answer is not a no
        for target in ("refs/heads/other", "refs/tags/v", "refs/heads/gone"):
            with self.subTest(target=target):
                if target != "refs/heads/gone":
                    self.git("update-ref", target, self.base, cwd=self.remote)
                self.git("symbolic-ref", "refs/heads/main", target, cwd=self.remote)
                before = self.git("for-each-ref", cwd=self.remote)
                refused()
                self.claims = Claims()
                self.assertEqual(self.act(facts=self.facts(train_start=self.base)),
                                 Act("refused", "gate error: GitUnavailable", self.sha))
                self.assertEqual((self.rec.pushes(), self.claims.held, self.claims.released), ([], set(), [self.sha]))
                self.assertEqual(self.git("for-each-ref", cwd=self.remote), before)

    def test_neg_folder_that_is_not_a_whole_repository_starts_no_git(self) -> None:
        outside = self.seeded(self.outside / "o.git")
        places = [self.root / "gitfile", self.root / "wt", self.work / ".git" / "worktrees" / "wt"]
        places[0].mkdir()
        (places[0] / ".git").write_text(f"gitdir: {outside}\n", encoding="utf-8", newline="\n")
        self.git("worktree", "add", "-q", "--detach", str(places[1]), self.base)
        # A name that ends in a blank strip() would remove: the sibling, not the folder itself.
        blank = "\u00a0"
        self.seeded(self.root / f"sibling.git{blank}")
        for name, text in (("sibling.git", str(self.root / f"sibling.git{blank}")), ("common.git", str(outside)),
                           ("empty.git", "")):
            places.append(self.seeded(self.root / name))
            (places[-1] / "commondir").write_text(text, encoding="utf-8", newline="\n")
        for part in ("HEAD", "objects", "refs"):
            places.append(self.seeded(self.root / f"no-{part}.git"))
            (places[-1] / part).rename(self.outside / part)
        places.append(self.seeded(self.root / "head-folder.git"))
        (places[-1] / "HEAD").unlink()
        (places[-1] / "HEAD").mkdir()
        for place in places:
            with mock.patch.object(m, "_spawn_owned") as spawn:
                self.refused_everywhere(place, r"not a whole one \(a worktree checkout is not valid here\)")
            spawn.assert_not_called()
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=outside), self.base)

    def test_neg_directory_git_does_not_accept_beside_a_git_junction(self) -> None:
        place, outside = self.seeded(self.root / "plain"), self.seeded(self.outside / "o.git")
        (place / "HEAD").write_text("junk\n", encoding="ascii")
        link_dir(self.root / "plain.git", outside)
        self.refused_everywhere(place, "or git does not accept it")
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=outside), self.base)

    def test_neg_include_in_the_config_is_never_opened(self) -> None:
        broken = self.outside / "inc"
        broken.write_text("[broken\n", encoding="ascii")
        for number, section in enumerate(("include", 'includeIf "gitdir:**"')):
            place = self.seeded(self.root / f"inc{number}.git")
            with (place / "config").open("a", encoding="utf-8", newline="\n") as config:
                config.write(f"[{section}]\n\tpath = {broken.as_posix()}\n")
            seen = self.spied(lambda place=place: self.refused_everywhere(place, "config redirects a remote"))
            # Git answers 0 for this file only while it does not open the broken one.
            asked = [got for args, got in seen if args[0] == "config" and str(place / "config") in args]
            self.assertEqual([(rc, "include" in keys) for rc, keys in asked], [(0, True)] * 4)

    def test_neg_link_in_the_path_itself(self) -> None:
        (self.root / "inner").mkdir()
        self.seeded(self.root / "inner" / "r.git")
        link_dir(self.root / "link", self.root / "inner")
        self.refused_everywhere(self.root / "link" / "r.git", "path goes through a link")
        link_dir(self.tmp / "root-link", self.root)
        with self.assertRaisesRegex(GitUnavailable, "path goes through a link"):
            temp_git(self.tmp / "root-link")(self.work, "push", str(self.remote), self.spec)
        # Top down: the link is refused before anything behind it is looked at.
        with self.assertRaisesRegex(GitUnavailable, "path goes through a link"):
            m._plain(self.root / "link" / "missing")
        # A folder that is gone after the look at its links is an error, not an answer.
        with mock.patch.object(Path, "lstat", lambda _path: os.lstat(self.root)), self.assertRaises(FileNotFoundError):
            m._plain(self.root / "gone")

    def test_neg_name_git_would_read_as_another_folder(self) -> None:
        # Git gets U+FFFD for half a character pair, and that name can be a link to outside.
        place = self.root / "r\ud800.git"
        self.seeded(self.root / "r.git").rename(place)
        link_dir(self.root / "r\ufffd.git", self.seeded(self.outside / "o.git"))
        with mock.patch.object(m, "_spawn_owned") as spawn:
            self.refused_everywhere(place, "^UnicodeEncodeError$")
        spawn.assert_not_called()

    def test_neg_dead_git_link_is_named(self) -> None:
        place, gone = self.seeded(self.root / "dead.git"), self.outside / "gone"
        gone.mkdir()
        link_dir(place / ".git", gone)
        gone.rmdir()
        self.refused_everywhere(place, "the .git entry leads to another place")

    def test_neg_network_device_and_relative_names_are_refused_untouched(self) -> None:
        full = str(self.remote)
        reason = "not an absolute path on a local drive"
        for name in (f"\\\\localhost\\{full[0]}${full[2:]}", "\\\\?\\" + full, "\\\\.\\" + full, "remote.git",
                     full[2:], full[:2] + "remote.git"):
            with self.subTest(name=name):
                with (mock.patch.object(Path, "lstat") as lstat, mock.patch.object(Path, "resolve") as resolve,
                      self.assertRaisesRegex(GitUnavailable, reason)):
                    m._plain(Path(name))
                self.assertEqual((lstat.call_count, resolve.call_count), (0, 0))
                self.refused_everywhere(Path(name), reason)
                with self.assertRaisesRegex(GitUnavailable, reason):
                    temp_git(Path(name))(self.work, "push", full, self.spec)
        # A drive letter that stands for a network folder shows it only once resolved.
        with (mock.patch.object(Path, "resolve", lambda path, strict=False: Path("//server/share/r")),
              self.assertRaisesRegex(GitUnavailable, reason)):
            m._plain(self.remote)

    def test_neg_repository_with_too_many_entries(self) -> None:
        self.assertEqual(m._MAX_ENTRIES, 10_000)
        count = sum(1 for _ in self.remote.rglob("*"))
        with mock.patch.object(m, "_MAX_ENTRIES", count):
            m._refuse_links(self.remote)
        with mock.patch.object(m, "_MAX_ENTRIES", count - 1):
            self.refused_everywhere(self.remote, "repository holds too many entries")

    def test_many_loose_objects_pass_and_a_junction_among_them_does_not(self) -> None:
        # Only the remote may hold loose objects, up to the cap.
        run, files = temp_git(self.root), []
        for i in range(10_001):
            fan = self.remote / "objects" / f"{i % 256:02x}"
            fan.mkdir(exist_ok=True)
            files.append(fan / f"{i:038x}")
            files[-1].write_bytes(b"x")
        fetch = ("fetch", "--no-tags", str(self.remote), "refs/heads/main")
        with self.assertRaisesRegex(GitUnavailable, "^repository holds too many entries$"):
            run(self.work, *fetch)
        for path in files[9_000:]:
            path.unlink()
        self.assertEqual(run(self.work, *fetch)[0], 0)
        link_dir(self.remote / "objects" / "ff" / ("f" * 38), self.outside)
        with self.assertRaisesRegex(GitUnavailable, "^repository holds a link$"):
            run(self.work, *fetch)

    def loose(self) -> None:
        """The source is refused for its loose objects, by the runner and by ``act``."""
        reason = "^loose objects: make the source with git clone --no-local$"
        with self.assertRaisesRegex(GitUnavailable, reason):
            temp_git(self.root)(self.work, "rev-parse", "--verify", "--quiet", f"{self.sha}^{{commit}}")
        self.refused_and_free(self.act(), "gate error: GitUnavailable")

    def test_neg_loose_object_with_other_content_is_refused(self) -> None:
        old = b"x = 1\nSCHEMA_VERSION = 10\n"
        self.sha = self.commit("jarvis/memory.py", "x = 1\nSCHEMA_VERSION = 11\n", pack=False)
        self.git("push", "-q", str(self.remote), f"{self.sha}:refs/heads/other")
        blob = self.git("rev-parse", f"{self.sha}:jarvis/memory.py")
        path = self.work / ".git" / "objects" / blob[:2] / blob[2:]
        path.chmod(0o666)
        path.write_bytes(zlib.compress(b"blob %d\0" % len(old) + old))
        self.assertIn("SCHEMA_VERSION = 10", self.git("show", f"{self.sha}:jarvis/memory.py"))  # git believes it
        self.loose()
        clone = self.root / "clone"
        self.assertNotEqual(self.g(self.root, "clone", "-q", "--no-local", str(self.work), str(clone))[0], 0)

    def test_neg_any_entry_beside_pack_and_info_is_loose(self) -> None:
        for name in ("ab", "Pack2", "x"):
            with self.subTest(name=name):
                entry = self.work / ".git" / "objects" / name
                entry.mkdir()
                self.claims = Claims()
                self.loose()
                entry.rmdir()
        (self.work / ".git" / "objects" / "file").write_bytes(b"")
        self.claims = Claims()
        self.loose()

    def test_own_fetch_leaves_no_loose_object(self) -> None:
        clone = self.root / "clone"
        self.git("clone", "-q", "--no-local", str(self.work), str(clone), cwd=self.root)
        self.git("checkout", "-q", "-b", "up", self.base, cwd=clone)
        self.git("commit", "-q", "--allow-empty", "-m", "up", cwd=clone)
        self.git("push", "-q", str(self.remote), "up:refs/heads/main", cwd=clone)
        self.base = self.remote_main()  # one object the source does not have
        for checks in (2, 0):  # before the first read and after the fetched pack; then nothing is new
            self.claims = Claims()
            seen = self.spied(lambda: self.refused_and_free(self.act(), "not a fast-forward of remote main"))
            self.assertEqual([args[0] for args, _got in seen].count("verify-pack"), checks)
            objects = self.work / ".git" / "objects"
            self.assertLessEqual({p.name for p in objects.iterdir()}, {"pack", "info"})

    def packs(self) -> dict[str, Path]:
        """The files of the one pack of the source, by ending."""
        return {path.suffix: path for path in (self.work / ".git" / "objects" / "pack").iterdir()}

    def bad_packs(self, reason: str) -> None:
        """The source is refused for its packs before git reads an object, by the runner and by ``act``."""
        def refused() -> None:
            with self.assertRaisesRegex(GitUnavailable, reason):
                temp_git(self.root)(self.work, "rev-parse", "--verify", "--quiet", f"{self.sha}^{{commit}}")

        self.assertFalse(any("--verify" in args for args, _got in self.spied(refused)))
        self.claims = Claims()
        self.refused_and_free(self.act(), "gate error: GitUnavailable")

    def test_neg_changed_index_or_pack_is_refused(self) -> None:
        old, new = (f"x = 1\nSCHEMA_VERSION = {n}\n" for n in (10, 11))
        self.sha = self.commit("jarvis/memory.py", new, pack=False)
        self.git("-c", "pack.compression=0", "repack", "-adFkq")
        ids = [self.git("rev-parse", f"{sha}:jarvis") for sha in (self.sha, self.base)]
        files = self.packs()
        good = {end: path.read_bytes() for end, path in files.items()}

        def index_lies(data: dict[str, bytearray]) -> None:
            table = data[".idx"]
            count = struct.unpack_from(">I", table, 8 + 255 * 4)[0]
            names = [table[i:i + 20].hex() for i in range(1032, 1032 + 20 * count, 20)]
            mine, other = (1032 + 24 * count + 4 * names.index(i) for i in ids)
            table[mine:mine + 4] = table[other:other + 4]

        def pack_lies(data: dict[str, bytearray]) -> None:
            stored = [zlib.compress(text.encode(), 0) for text in (new, old)]
            self.assertEqual(data[".pack"].count(stored[0]), 1)
            data[".pack"] = data[".pack"].replace(*stored)

        for lie in (index_lies, pack_lies):
            with self.subTest(lie=lie.__name__):
                data = {end: bytearray(content) for end, content in good.items()}
                lie(data)
                # Every checksum is right again: the last 20 bytes, and in the other files the pack's before them.
                for end in sorted(data, key=lambda end: end != ".pack"):
                    if end != ".pack":
                        data[end][-40:-20] = data[".pack"][-20:]
                    data[end][-20:] = hashlib.sha1(data[end][:-20], usedforsecurity=False).digest()
                    files[end].chmod(0o666)
                    files[end].write_bytes(data[end])
                self.assertEqual(self.git("show", f"{self.sha}:jarvis/memory.py"), old.rstrip())  # git believes it
                self.bad_packs("^a pack of the source does not hold what its index says$")

    def test_neg_swapped_pack_is_refused(self) -> None:
        self.enterContext(mock.patch.object(self, "ct", return_value=self.ct()))  # git reads the pack for it
        files = self.packs()
        other = next((self.remote / "objects" / "pack").glob("*.pack"))
        files[".pack"].chmod(0o666)
        files[".pack"].write_bytes(other.read_bytes())
        self.bad_packs("^a pack of the source does not hold what its index says$")

    def test_neg_other_file_beside_the_packs_is_refused(self) -> None:
        place, stem = self.work / ".git" / "objects" / "pack", self.packs()[".pack"].stem
        self.git("multi-pack-index", "write")
        self.assertTrue((place / "multi-pack-index").is_file())
        self.bad_packs("^the source holds another file than packs: multi-pack-index$")
        (place / "multi-pack-index").unlink()
        for name in (f"{stem}.bitmap", f"{stem}.keep", f"{stem}.promisor", f"{stem}.mtimes", f"pack-{'A' * 40}.idx",
                     f"pack-{'a' * 39}.idx", f"pack-{SHA}.IDX", f"{SHA}.idx", "tmp_pack_x"):
            with self.subTest(name=name):
                (place / name).write_bytes(b"")
                self.bad_packs(f"^the source holds another file than packs: {name}$")
                (place / name).unlink()
        for name in ("multi-pack-index.d", f"pack-{SHA}.pack"):
            with self.subTest(name=name):
                (place / name).mkdir()
                self.bad_packs(f"^the source holds another file than packs: {name}$")
                (place / name).rmdir()

    def test_neg_half_a_pack_is_refused(self) -> None:
        for end, path in self.packs().items():
            with self.subTest(end=end):
                half = path.with_name(f"pack-{SHA}{end}")
                shutil.copyfile(path, half)
                self.bad_packs("^the source holds a pack without its index or an index without its pack$")
                half.unlink()

    def test_one_push_checks_the_packs_once(self) -> None:
        clone, got = self.root / "clone", []
        self.git("clone", "-q", "--no-local", "--branch", "cand", str(self.work), str(clone), cwd=self.root)
        seen = [args[0] for args, _got in self.spied(lambda: got.append(self.act(repo=clone)))]
        self.assertEqual(got, [Act("pushed", got[0].reason, self.sha)])
        self.assertEqual((seen.count("verify-pack"), self.remote_main()), (1, self.sha))
        self.assertLess(seen.index("verify-pack"), seen.index("merge-base"))

    def test_packs_are_checked_again_only_when_the_listing_changed(self) -> None:
        run, twin = temp_git(self.root), self.root / "twin"
        ask = ("rev-parse", "--verify", "--quiet", f"{self.sha}^{{commit}}")
        shutil.copytree(self.work, twin)  # the same names, sizes and change times

        def checks(place: Path) -> int:
            return [args[0] for args, _got in self.spied(lambda: run(place, *ask))].count("verify-pack")

        def failed() -> None:
            with self.assertRaisesRegex(GitUnavailable, "does not hold what its index says"):
                run(self.work, *ask)

        self.spied(failed, {"verify-pack": (1, "")})  # a check that failed is not remembered
        self.assertEqual([checks(place) for place in (self.work, twin, self.work, twin)], [1, 1, 0, 0])
        for end, path in self.packs().items():
            with self.subTest(end=end):
                path.chmod(0o666)
                os.utime(path, ns=(1, path.stat().st_mtime_ns + 10**9))
                self.assertEqual([checks(self.work), checks(self.work)], [1, 0])

    def test_only_the_pack_check_gets_the_longer_limit(self) -> None:
        for name, limit in (("verify-pack", 180.0), ("ls-tree", m._TIMEOUT_S)):
            popen = mock.Mock(stdout=mock.Mock(read=lambda n: b""), stderr=mock.Mock(read=lambda n: b""))
            popen.wait.return_value = 0
            with mock.patch.object(m, "_spawn_owned", return_value=(popen, 1)), mock.patch.object(m, "owned_process"):
                m._spawn(self.root, self.work, ("--git-dir=x", name))
            self.assertEqual(popen.wait.call_args_list[0], mock.call(timeout=limit))

    def test_object_files_get_no_look_of_their_own(self) -> None:
        at, looked = self.work / ".git", []
        fan = at / "objects" / "ab"
        fan.mkdir(exist_ok=True)
        files = [fan / f"{i:038x}" for i in range(200)]
        for path in files:
            path.write_bytes(b"x")

        def spy(real: Callable[..., Any]) -> Callable[..., Any]:
            def look(path: Any, *args: Any, **kwargs: Any) -> Any:
                looked.append(Path(path))
                return real(path, *args, **kwargs)
            return look

        with mock.patch.object(os, "stat", spy(os.stat)), mock.patch.object(os, "lstat", spy(os.lstat)):
            m._refuse_links(at)
        self.assertIn(at / "HEAD", looked)  # its link count is not in the listing
        self.assertEqual([path for path in files if path in looked], [])

    def test_blank_at_the_end_of_git_output_is_kept(self) -> None:
        text = " a\u00a0"
        sha = self.commit("n.txt", text + "\n")
        at = self.work / ".git"
        self.assertEqual(m._spawn(self.root, at, (f"--git-dir={at}", "show", f"{sha}:n.txt")), (0, text))


class ClaimTests(unittest.TestCase):
    """The claim rules alone, with a stand-in for push_main."""

    def setUp(self) -> None:
        fresh = mock.patch.object(m, "_OURS", set())
        fresh.start()
        self.addCleanup(fresh.stop)

    def act(self, claims: object, verdict: Any = None, candidate: object = SHA) -> tuple[Act, mock.Mock]:
        side = verdict if isinstance(verdict, Exception) else None
        with mock.patch.object(m, "push_main", side_effect=side, return_value=verdict) as push:
            got = act(candidate, lambda g: True, claims, git=mock.Mock(), repo=None, remote=LOCAL,
                      approval_name=None, approval=None, author_lane=None, ci_state=mock.Mock(), now=mock.Mock(), facts=None)
        return got, push

    def test_neg_candidate_must_be_a_full_sha(self) -> None:
        for bad in (None, 7, b"a" * 40, "main", "A" * 40, SHA + "\n", SHA[:-1], type("S", (str,), {})(SHA)):
            with self.subTest(bad=bad):
                claims = Claims()
                got, push = self.act(claims, candidate=bad)
                self.assertEqual(got, Act("refused", "candidate_not_a_sha"))
                push.assert_not_called()
                self.assertEqual(claims.held, set())

    def test_neg_unclear_claim_never_pushes_and_is_not_released(self) -> None:
        for answer in (OSError("disk"), None, 1, "True", 0):
            with self.subTest(answer=answer):
                store = mock.Mock()
                store.claim.side_effect = [answer]  # an exception instance is raised
                got, push = self.act(store)
                self.assertEqual(got, Act("refused", "claim_failed", SHA))
                push.assert_not_called()
                store.release.assert_not_called()

    def test_neg_store_without_claim_or_release(self) -> None:
        store, no_release = mock.Mock(spec=["claim"]), mock.Mock(release="x")
        for bad in (None, store, no_release, mock.Mock(claim="x")):
            got, push = self.act(bad)
            self.assertEqual(got, Act("refused", "claim_failed", SHA))
            push.assert_not_called()
        for left in (store, no_release):
            left.claim.assert_not_called()  # never take what cannot be given back

    def test_neg_raise_or_a_push_nobody_saw_keeps_the_claim(self) -> None:
        for verdict, reason in ((RuntimeError("x"), "push_main raised RuntimeError"),
                                (Verdict("pushed", "r", SHA), "r")):
            with self.subTest(verdict=verdict):
                claims = Claims()
                self.assertEqual(self.act(claims, verdict)[0], Act("unknown", reason, SHA))
                self.assertEqual((claims.held, claims.released), ({SHA}, []))

    def test_neg_pushed_answer_for_another_sha_is_unknown(self) -> None:
        def other(git: Any, *rest: object) -> Verdict:
            git(None, "push", str(LOCAL), f"{SHA}:refs/heads/main")
            return Verdict("pushed", "r", "b" * 40)

        claims = Claims()
        with mock.patch.object(m, "push_main", other):
            got = act(SHA, lambda g: True, claims, git=mock.Mock(), repo=None, remote=LOCAL, approval_name=None,
                      approval=None, author_lane=None, ci_state=mock.Mock(), now=mock.Mock(), facts=None)
        self.assertEqual((got, claims.held), (Act("unknown", "r", SHA), {SHA}))

    def test_neg_nothing_sent_after_an_earlier_push_keeps_the_claim(self) -> None:
        for sent, outcome, held in ((1, "unknown", {SHA}), (0, "refused", set())):
            def pushes(git: Any, *rest: object, sent: int = sent) -> Verdict:
                for _ in range(sent):
                    git(None, "push", str(LOCAL), f"{SHA}:refs/heads/main")
                with self.assertRaises(m.NothingSent):
                    git(None, "push", str(LOCAL), f"{SHA}:refs/heads/main")
                return Verdict("blocked", "r")

            claims, git = Claims(), mock.Mock(side_effect=[(1, "")] * sent + [m.NothingSent("x")])
            with self.subTest(sent=sent), mock.patch.object(m, "push_main", pushes):
                got = act(SHA, lambda g: True, claims, git=git, repo=None, remote=LOCAL, approval_name=None,
                          approval=None, author_lane=None, ci_state=mock.Mock(), now=mock.Mock(), facts=None)
                self.assertEqual((got, claims.held), (Act(outcome, "r", SHA), held))

    def test_neg_push_that_is_not_for_the_claimed_sha_never_reaches_git(self) -> None:
        for spec in ("s", f"{'b' * 40}:refs/heads/main", f"{SHA}:refs/heads/x", f"+{SHA}:refs/heads/main",
                     f"{SHA}^{{commit}}:refs/heads/main"):
            def other(git: Any, *rest: object, spec: str = spec) -> Verdict:
                with self.assertRaises(m.NothingSent):
                    git(None, "push", str(LOCAL), spec)
                return Verdict("blocked", "r")

            claims, git = Claims(), mock.Mock()
            with self.subTest(spec=spec), mock.patch.object(m, "push_main", other):
                got = act(SHA, lambda g: True, claims, git=git, repo=None, remote=LOCAL, approval_name=None,
                          approval=None, author_lane=None, ci_state=mock.Mock(), now=mock.Mock(), facts=None)
                self.assertEqual((got, claims.held), (Act("refused", "r", SHA), set()))
                git.assert_not_called()

    def test_neg_store_that_raises_on_release_keeps_the_sha(self) -> None:
        claims = Claims()
        with mock.patch.object(claims, "release", side_effect=OSError("disk")):
            got = self.act(claims, Verdict("refused", "r"))[0]
        self.assertEqual(got, Act("refused", "release_failed: r", SHA))
        self.assertEqual(self.act(claims)[0], Act("refused", "already_claimed", SHA))

    def test_neg_another_refspec_is_refused(self) -> None:
        url, flags = m.PINNED_REMOTE, ("--no-follow-tags", "--no-recurse-submodules")
        spec, main = f"{SHA}^{{commit}}:refs/heads/main", "refs/heads/main"
        cases: list[tuple[object, tuple[Any, ...]]] = [(url, (*flags, url, bad)) for bad in (
            f"{'b' * 40}^{{commit}}:{main}", f"{SHA}^{{commit}}:refs/heads/x", f"+{spec}", f"{SHA}:{main}",
            f"{SHA}^{{}}:{main}", f"{SHA}^{{tag}}:{main}", f":{main}", spec + "\n", " " + spec, "")]
        cases += [(url, (*flags, url, spec, extra)) for extra in (spec, f"{SHA}:refs/heads/x", "--force")]
        cases += [(url, args) for args in (
            (url, spec), (url, f"{SHA}:{main}"), (flags[0], url, spec), (flags[1], url, spec),
            (flags[1], flags[0], url, spec), ("--force", *flags, url, spec), (*flags, "--force", url, spec),
            (*flags, str(LOCAL), spec), (str(LOCAL), f"{SHA}:{main}"), (*flags, "origin", spec),
            (*flags, url + "/", spec), ())]
        cases += [(LOCAL, (*flags, url, spec)), (LOCAL, (*flags, str(LOCAL), spec)), (LOCAL, (str(LOCAL), spec)),
                  ("origin", (*flags, "origin", spec)), ("origin", ("origin", f"{SHA}:{main}")),
                  (url + "/", (*flags, url, spec)), (None, (*flags, url, spec))]
        cases += [(remote, args) for remote in (None, "origin", "", url + "/") for args in (  # no remote, no push
            ("", f"{SHA}:{main}"), (None, f"{SHA}:{main}"), (*flags, "", spec), (*flags, None, spec))]

        def tried(remote: object, args: tuple[Any, ...]) -> tuple[Act, set[str], mock.Mock, list[str]]:
            stopped: list[str] = []

            def push(git: Any, *rest: object) -> Verdict:
                try:
                    git(None, "push", *args)
                except m.NothingSent as exc:
                    stopped.append(str(exc))
                return Verdict("blocked", "r")

            claims, git = Claims(), mock.Mock(return_value=(1, ""))
            with mock.patch.object(m, "push_main", push):
                got = act(SHA, lambda g: True, claims, git=git, repo=None, remote=remote, approval_name=None,
                          approval=None, author_lane=None, ci_state=mock.Mock(), now=mock.Mock(), facts=None)
            return got, claims.held, git, stopped

        for remote, args in cases:
            with self.subTest(remote=str(remote)[:30], args=args):
                got, held, git, stopped = tried(remote, args)
                self.assertEqual((got, held), (Act("refused", "r", SHA), set()))
                self.assertEqual(stopped, ["the push is not for the claimed sha"])
                git.assert_not_called()
        # The control: the one right form does get to git, and from then on the claim is kept.
        got, held, git, stopped = tried(url, (*flags, url, spec))
        self.assertEqual((got, held, stopped), (Act("unknown", "r", SHA), {SHA}, []))
        git.assert_called_once_with(None, "push", *flags, url, spec)

    def test_neg_a_store_without_one_of_its_methods_is_never_claimed(self) -> None:
        names = ("claim", "release", "remote_of", "adopt", "settle", "settled")
        for name in names:
            for how in ("missing", "not callable"):
                store = mock.Mock(spec=[n for n in names if n != name or how != "missing"])
                if how != "missing":
                    setattr(store, name, "x")
                with self.subTest(name=name, how=how):
                    got, push = self.act(store)
                    self.assertEqual(got, Act("refused", "claim_failed", SHA))
                    push.assert_not_called()
                    if name != "claim":
                        store.claim.assert_not_called()
                    self.assertEqual(m._OURS, set())


class RestartTests(RepoCase):
    """A claim left by a process that ended: settled by remote main, never by a second push."""

    def restart(self) -> None:
        """Only the durable store lives on; the process memory is empty."""
        m._OURS.clear()

    def open_claim(self) -> None:
        self.restart()
        self.claims = Claims()
        self.claims.held.add(self.sha)
        self.claims.remotes[self.sha] = str(self.remote)
        self.rec.calls.clear()

    def land(self) -> None:
        self.git("push", "-q", str(self.remote), f"{self.sha}:refs/heads/main")
        self.pack(self.remote)

    def test_claim_after_restart_done_freed_or_blocked(self) -> None:
        with self.subTest("blocked"):
            for call, answer in (("ls-remote", (1, "")), ("ls-remote", (0, "")), ("ls-remote", OSError("gone")),
                                 ("fetch", (1, "")), ("rev-parse", (1, "")), ("rev-parse", (0, "main\n")),
                                 ("merge-base", (128, "")), ("merge-base", (True, "")), ("merge-base", (None, "")),
                                 ("fetch", OSError("gone")), ("merge-base", OSError("gone"))):
                def git(cwd: Path, *args: str, call: str = call, answer: Any = answer) -> Any:
                    if args[0] != call:
                        return self.rec(cwd, *args)
                    if isinstance(answer, Exception):
                        raise answer
                    return answer

                with self.subTest(call=call, answer=answer):
                    self.open_claim()
                    got = self.act(git=git)
                    self.assertEqual((got.outcome, got.sha), ("refused", self.sha))
                    self.assertRegex(got.reason, r"\Aclaim_open: remote main unreadable: \w+\Z")
                    self.assertEqual((self.claims.held, self.claims.released, self.rec.pushes()), ({self.sha}, [], []))
        with self.subTest("freed"):  # the same process reads again once the remote answers
            self.assertEqual(self.act(), Act("refused", "claim_freed: not on remote main after a restart", self.sha))
            self.assertEqual((self.claims.held, self.claims.released, self.rec.pushes()), (set(), [self.sha], []))
            self.assertEqual(self.remote_main(), self.base)
            self.assertEqual(self.act().outcome, "pushed")  # free: the next call starts afresh
            self.assertEqual(len(self.rec.pushes()), 1)
        with self.subTest("done"):
            self.restart()
            self.claims.done.clear()  # the process ended before it could record its push
            self.rec.calls.clear()
            self.assertEqual(self.act(), Act("pushed", "found on remote main after a restart", self.sha))
            read = len(self.rec.calls)
            self.assertEqual(self.act(), Act("refused", "already_claimed", self.sha))  # done once
            self.assertEqual((len(self.rec.calls), self.rec.pushes()), (read, []))
            self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, [self.sha]))

    def test_claim_after_restart_is_done_when_main_moved_past_the_sha(self) -> None:
        self.commit("c.txt", "c\n")
        self.git("push", "-q", str(self.remote), "cand:refs/heads/main")
        self.pack(self.remote)
        self.open_claim()
        self.assertEqual(self.act(), Act("pushed", "found on remote main after a restart", self.sha))
        self.assertEqual((self.claims.held, self.rec.pushes()), ({self.sha}, []))

    def test_neg_a_doubtful_read_blocks_even_when_the_later_answers_look_clear(self) -> None:
        old = self.base + "\n"  # what an earlier fetch left in FETCH_HEAD
        for fetch, head in ((1, (0, old)), (128, (0, old)), (0, (1, old)), (0, (0, "")), (0, (0, self.base[:12])),
                            (0, (0, old + old)), (0, (0, "refs/heads/main\n"))):
            for there in (0, 1):
                calls: list[str] = []

                def git(cwd: Path, *args: str, calls: list[str] = calls, fetch: int = fetch,
                        head: tuple[int, str] = head, there: int = there) -> tuple[int, str]:
                    calls.append(args[0])
                    return {"ls-remote": (0, self.base + "\trefs/heads/main"), "fetch": (fetch, ""),
                            "rev-parse": head, "merge-base": (there, "")}[args[0]]

                with self.subTest(fetch=fetch, head=head, there=there):
                    self.open_claim()
                    self.assertEqual(self.act(git=git),
                                     Act("refused", "claim_open: remote main unreadable: GitUnavailable", self.sha))
                    self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))
                    self.assertEqual(calls, ["ls-remote", "fetch"] if fetch else ["ls-remote", "fetch", "rev-parse"])

    def test_neg_a_return_code_that_only_equals_zero_settles_nothing(self) -> None:  # CDX F5
        old, order = self.base + "\n", ["ls-remote", "fetch", "rev-parse"]
        for call in order:
            for rc, there in itertools.product((False, 0.0, None, "0"), (0, 1)):
                calls: list[str] = []

                def git(cwd: Path, *args: str, calls: list[str] = calls, call: str = call, rc: Any = rc,
                        there: int = there) -> Any:
                    calls.append(args[0])
                    code, out = {"ls-remote": (0, self.base + "\trefs/heads/main"), "fetch": (0, ""),
                                 "rev-parse": (0, old), "merge-base": (there, "")}[args[0]]
                    return (rc if args[0] == call else code), out

                with self.subTest(call=call, rc=rc, there=there):
                    self.open_claim()
                    self.assertEqual(self.act(git=git),
                                     Act("refused", "claim_open: remote main unreadable: GitUnavailable", self.sha))
                    self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))
                    self.assertEqual(calls, order[:order.index(call) + 1])

    def stays_open(self, calls: list[str], **over: Any) -> None:
        """The claim is neither settled nor freed, and git was asked for exactly ``calls``."""
        self.open_claim()
        with mock.patch.object(self, "remote_main", return_value=self.base):  # the facts need one; main may be gone
            got = self.act(**over)
        self.assertEqual(got, Act("refused", "claim_open: remote main unreadable: GitUnavailable", self.sha))
        self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))
        self.assertEqual([c[0] for c in self.rec.calls], calls)

    def test_neg_ref_that_only_ends_in_main_settles_no_open_claim(self) -> None:  # CDX-FIX F1
        """Without a refs/heads/main git fetches such a ref in its place, with rc 0."""
        self.git("push", "-q", str(self.remote), f"{self.sha}:refs/heads/keep")
        self.pack(self.remote)
        for ref in ("refs/heads/refs/heads/main", "refs/tags/refs/heads/main", "refs/heads/x/refs/heads/main",
                    "refs/x/refs/heads/main"):
            for main, at in itertools.product((None, self.base, self.sha), (self.sha, self.base)):
                with self.subTest(ref=ref, main=main, at=at):
                    self.git("update-ref", ref, at, cwd=self.remote)
                    if main:
                        self.git("update-ref", "refs/heads/main", main, cwd=self.remote)
                    else:
                        self.git("update-ref", "-d", "refs/heads/main", cwd=self.remote)
                    before = self.git("for-each-ref", cwd=self.remote)
                    self.stays_open(["ls-remote"])
                    self.assertEqual(self.git("for-each-ref", cwd=self.remote), before)
            self.git("update-ref", "-d", ref, cwd=self.remote)
        self.assertEqual(self.act(), Act("pushed", "found on remote main after a restart", self.sha))  # main alone again

    def test_neg_missing_main_neither_settles_nor_frees(self) -> None:  # CDX-FIX F1
        self.git("push", "-q", str(self.remote), f"{self.sha}:refs/heads/keep")
        self.pack(self.remote)
        self.git("update-ref", "-d", "refs/heads/main", cwd=self.remote)
        self.stays_open(["ls-remote"])
        self.git("update-ref", "refs/heads/main", self.base, cwd=self.remote)
        self.assertEqual(self.act(), Act("refused", "claim_freed: not on remote main after a restart", self.sha))

    def test_neg_main_that_moves_between_look_and_fetch_settles_nothing(self) -> None:  # CDX-FIX F1
        self.git("push", "-q", str(self.remote), f"{self.sha}:refs/heads/keep")
        self.pack(self.remote)
        for name, then in (("to the sha", self.sha), ("away from the sha", self.base)):
            def hook(args: tuple[str, ...], then: str = then) -> None:
                if args[0] == "fetch":
                    self.git("update-ref", "refs/heads/main", then, cwd=self.remote)

            with self.subTest(name):
                self.rec.hook = hook
                self.stays_open(["ls-remote", "fetch", "rev-parse"])
                self.assertEqual(self.remote_main(), then)
        self.rec.hook = None
        self.assertEqual(self.act(), Act("refused", "claim_freed: not on remote main after a restart", self.sha))

    def test_neg_look_that_is_not_the_exact_main_line_settles_nothing(self) -> None:  # CDX-FIX F1
        line = self.base + "\trefs/heads/main"
        for shown in ("", self.base, line + "2", "0" + line, line + "\n", line.replace("\t", " "), "A" + line[1:],
                      f"{self.base}\trefs/heads/refs/heads/main", f"{line}\n{self.base}\trefs/x/refs/heads/main",
                      line.encode(), None):
            def git(cwd: Path, *args: str, shown: Any = shown) -> Any:
                self.rec.calls.append(args)
                return {"ls-remote": (0, shown), "fetch": (0, ""), "rev-parse": (0, self.base), "merge-base": (1, "")}[args[0]]

            with self.subTest(shown=shown):
                self.stays_open(["ls-remote"], git=git)

    def logged(self, name: str, log: list[str]) -> Any:
        """The store's method ``name``, with a line in ``log`` for each call."""
        real = getattr(self.claims, name)

        def call(sha: str, *remote: object) -> object:
            log.append(name)
            return real(sha, *remote)

        return mock.patch.object(self.claims, name, call)

    def test_neg_claim_and_mark_change_under_one_hold_of_the_lock(self) -> None:  # CDX F13, CDX-FIX F4
        """In a gap a second caller could take the sha between the store's release and our mark's end."""
        take, give = ["lock", "claim", "mark", "unlock"], ["lock", "release", "unmark", "unlock"]
        for name, is_open, over, want, held in (
                ("a refused push", False, {"approval": None}, take + give, set()),
                ("an open claim that is freed", True, {}, take + give, set()),
                ("an open claim that is not read", True, {"git": mock.Mock(side_effect=GitUnavailable("x"))},
                 take + ["lock", "unmark", "unlock"], {self.sha})):
            with self.subTest(name):
                self.open_claim()
                if not is_open:
                    self.claims.held.clear()
                lock = WatchedLock()
                with mock.patch.object(m, "_LOCK", lock), mock.patch.object(m, "_OURS", Marks(lock.log)), \
                        self.logged("claim", lock.log), self.logged("release", lock.log):
                    self.assertEqual(self.act(**over).outcome, "refused")
                    self.assertEqual((lock.log, self.claims.held, m._OURS), (want, held, set()))

    def test_neg_open_claim_with_no_local_path_stays_blocked_without_git(self) -> None:
        for over in ({"repo": None}, {"repo": Path("work")}, {"remote": str(self.remote)}, {"remote": "origin"},
                     {"remote": Path("remote.git")}, {"remote": Path("//host/share/r.git")}):
            with self.subTest(over=over):
                self.open_claim()
                self.assertEqual(self.act(**over),
                                 Act("refused", "claim_open: remote main unreadable: GitUnavailable", self.sha))
                self.assertEqual((self.rec.calls, self.claims.held, self.claims.released), ([], {self.sha}, []))

    def test_neg_an_answer_that_is_no_tuple_is_refused(self) -> None:  # CDX-N6PUSHFACTS1FIX2 F3
        """Indexed blindly, bytes that start with a zero byte read as "it worked"."""
        order = ["ls-remote", "fetch", "rev-parse", "rev-parse", "merge-base"]  # main, then the claimed sha
        texts = [self.base + "\trefs/heads/main", "", self.base, self.sha, ""]
        for step, text in enumerate(texts):  # each of the two rev-parse calls has its own turn
            for rc in (0, 1):
                for bad in (bytes([rc, 0]), bytearray([rc, 0]), [rc, text], {0: rc, 1: text}, None, rc, (), (rc,),
                            (rc, text, ""), (rc, text.encode()), (rc, None), (bool(rc), text), (float(rc), text),
                            (str(rc), text), type("T", (tuple,), {})((rc, text)), (rc, type("S", (str,), {})(text))):
                    def git(cwd: Path, *args: str, step: int = step, bad: Any = bad) -> Any:
                        self.rec.calls.append(args)
                        at = len(self.rec.calls) - 1
                        return bad if at == step else (0, texts[at])

                    with self.subTest(step=step, call=order[step], bad=bad):
                        self.stays_open(order[:step + 1], git=git)

    def test_neg_the_claimed_sha_counts_only_from_a_good_answer(self) -> None:  # CDX-N6PUSHFIT1 F4
        """The text alone is not enough: a failed rev-parse may still print the sha."""
        order = ["ls-remote", "fetch", "rev-parse", "rev-parse"]
        texts = [self.base + "\trefs/heads/main", "", self.base]
        for there in (0, 1):  # what merge-base would say: settle or free
            for answer in ((1, self.sha), (128, self.sha), (-1, self.sha + "\n"), (0, ""), (0, self.base),
                           (0, self.sha[:39]), (0, self.sha.upper() + "x"), (0, f"{self.sha}\n{self.sha}")):
                def git(cwd: Path, *args: str, there: int = there, answer: tuple[int, str] = answer) -> tuple[int, str]:
                    self.rec.calls.append(args)
                    at = len(self.rec.calls) - 1
                    return (0, texts[at]) if at < 3 else answer if at == 3 else (there, "")

                with self.subTest(there=there, answer=answer):
                    self.stays_open(order, git=git)
                    self.assertEqual(self.rec.calls[2][-1], "FETCH_HEAD^{commit}")
                    self.assertEqual(self.rec.calls[3][-1], self.sha + "^{commit}")
                    self.assertEqual(self.claims.done, set())

    def test_neg_a_refused_adoption_leaves_the_next_claim_its_mark(self) -> None:  # CDX-N6PUSHFIT1 F1
        """The foreign owner lets go right after it refused us, and a second caller here claims and pushes."""
        got: dict[str, Act] = {}
        pushing, go_on = threading.Event(), threading.Event()
        self.addCleanup(go_on.set)

        def hook(args: tuple[str, ...]) -> None:
            if args[0] == "push":
                pushing.set()
                go_on.wait(HANG)

        second = Rec(temp_git(self.root), hook)
        worker = threading.Thread(target=lambda: got.update(second=self.act(git=second)))

        class Gap(WatchedLock):
            def __exit__(lock, *exc: object) -> None:  # self is the test case
                super().__exit__(*exc)
                if not worker.ident:
                    self.claims.alive.clear()
                    self.claims.held.clear()
                    worker.start()
                    self.assertTrue(pushing.wait(HANG))

        self.open_claim()
        self.claims.alive.add(self.sha)
        with mock.patch.object(m, "_LOCK", Gap()):
            got["first"] = self.act()
            got["third"] = self.act()
            self.assertEqual((self.claims.held, self.claims.released, m._OURS), ({self.sha}, [], {self.sha}))
            go_on.set()
            worker.join(HANG)
        self.assertFalse(worker.is_alive())
        self.assertRegex(got["first"].reason, r"\Aclaim_open_owner: ")
        self.assertEqual(got["third"], Act("refused", "already_claimed", self.sha))
        self.assertEqual((got["second"].outcome, len(second.pushes()), self.rec.calls), ("pushed", 1, []))

    def test_neg_a_refused_open_claim_is_never_marked(self) -> None:  # CDX-N6PUSHFIT1 F1
        """No refusal before or at the adoption touches the marks; each one is made under one hold of the lock."""
        def gone(sha: str, remote: str) -> bool:
            self.claims.held.clear()
            self.claims.remotes.clear()
            return False

        for name, patched, over in (
                ("a live owner", {"adopt": mock.Mock(return_value=False)}, {}),
                ("released meanwhile", {"adopt": gone}, {}),
                ("adopt raises", {"adopt": mock.Mock(side_effect=OSError("disk"))}, {}),
                ("settled", {"settled": mock.Mock(return_value=True)}, {}),
                ("settled at the adoption", {"settled": mock.Mock(side_effect=[False, True])}, {}),
                ("unclear at the adoption", {"settled": mock.Mock(side_effect=[False, None])}, {}),
                ("raises after the adoption", {"settled": mock.Mock(side_effect=[False, OSError("disk")])}, {}),
                ("another remote", {"adopt": mock.Mock(return_value=True)}, {"remote": m.PINNED_REMOTE}),
                ("no repo", {"adopt": mock.Mock(return_value=True)}, {"repo": None})):
            with self.subTest(name):
                self.open_claim()
                lock = WatchedLock()
                with mock.patch.object(m, "_LOCK", lock), mock.patch.object(m, "_OURS", Marks(lock.log)), \
                        mock.patch.multiple(self.claims, **patched):
                    got = self.act(**over)
                self.assertEqual((got.outcome, lock.log), ("refused", ["lock", "unlock"]))
                self.assertRegex(got.reason, r"\A(claim_open|claim_failed\Z|already_settled)")
                self.assertNotRegex(got.reason, r"\Aclaim_open_no_remote")
                self.assertEqual((self.claims.released, self.rec.calls), ([], []))

    def test_neg_a_question_that_cannot_settle_takes_nothing_over(self) -> None:  # CDX-N6PUSHFIT1 F2
        """Ownership moved for nothing would shut out the process that asks with the right remote."""
        here = str(self.remote)
        for name, made_for, over in (
                ("another path", here, {"remote": self.root / "other.git"}),
                ("the pinned remote", here, {"remote": m.PINNED_REMOTE}),
                ("a claim for the pinned remote", m.PINNED_REMOTE, {}),
                ("both pinned", m.PINNED_REMOTE, {"remote": m.PINNED_REMOTE}),
                ("no usable remote", here, {"remote": here}), ("no remote at all", here, {"remote": None}),
                ("a claim without a remote", None, {}), ("an empty one", "", {}), ("no text", b"x", {}),
                ("neither", None, {"remote": None}),
                ("no repo", here, {"repo": None}), ("a relative repo", here, {"repo": Path("work")})):
            with self.subTest(name):
                self.open_claim()
                self.claims.remotes[self.sha] = made_for
                with mock.patch.object(self.claims, "adopt", return_value=True) as adopt:
                    self.assertRegex(self.act(**over).reason, r"\Aclaim_open")
                adopt.assert_not_called()
                self.assertEqual((self.claims.held, self.claims.released, self.rec.calls, m._OURS),
                                 ({self.sha}, [], [], set()))
        with self.subTest("settled"):
            self.open_claim()
            self.claims.settle(self.sha)
            with mock.patch.object(self.claims, "adopt") as adopt:
                self.assertRegex(self.act().reason, r"\Aalready_settled: ")
            adopt.assert_not_called()

    def test_adopt_names_the_repo(self) -> None:  # PK4TOOLS1 row 69 (L1004 F1)
        """The owner may let go after the look at the remote, and another process claim the sha for another one."""
        other = str(self.root / "other.git")
        self.open_claim()
        look = self.claims.remote_of

        def swapped(sha: str) -> object:
            seen = look(sha)
            self.claims.remotes[sha] = other  # that claim's process has ended too
            return seen

        with mock.patch.object(self.claims, "remote_of", swapped):
            self.assertRegex(self.act().reason, r"\Aclaim_open_owner: ")
        self.assertEqual((self.claims.adopted, self.claims.held, self.claims.released, self.rec.calls, m._OURS),
                         ([], {self.sha}, [], [], set()))
        with self.subTest("the claim that was asked for"):
            self.open_claim()
            self.act()
            self.assertEqual(self.claims.adopted, [(self.sha, str(self.remote))])

    def test_neg_paths_that_cannot_be_read_take_nothing_over(self) -> None:  # PK4TOOLS1 row 69 (L1004 F2)
        """Else a process with a usable clone could not adopt the claim while this one lives."""
        file, gone, empty = self.root / "a file", self.root / "gone", self.root / "empty"
        file.write_bytes(b"")
        empty.mkdir()
        looked, scan = [], os.scandir

        def watched(place: Any) -> Any:
            looked.append(str(place))
            return scan(place)

        for name, repo, remote in (("no such repo", gone, self.remote), ("no such remote", self.work, gone),
                                   ("a file as repo", file, self.remote), ("a file as remote", self.work, file),
                                   ("no repository", empty, self.remote), ("no repository there", self.work, empty),
                                   ("a network repo", Path("//host/share/r"), self.remote)):
            with self.subTest(name):
                self.open_claim()
                self.claims.remotes[self.sha] = str(remote)
                looked.clear()
                with mock.patch.object(m.os, "scandir", watched):
                    got = self.act(repo=repo, remote=remote)
                self.assertRegex(got.reason, r"\Aclaim_open: remote main unreadable: \w+\Z")
                self.assertEqual((self.claims.adopted, self.claims.held, self.rec.calls, m._OURS),
                                 ([], {self.sha}, [], set()))
                self.assertFalse([place for place in looked if "host" in place])

    def test_neg_remote_main_is_never_asked_without_local_paths(self) -> None:
        """The reader holds this rule by itself, not only through its caller."""
        here = str(self.remote)
        for repo, remote in ((None, here), (str(self.work), here), (Path("work"), here), (self.work, None),
                             (self.work, m.PINNED_REMOTE)):
            with self.subTest(repo=repo, remote=remote), self.assertRaises(GitUnavailable):
                m._on_remote_main(self.rec, repo, remote, self.sha)
        self.assertEqual(self.rec.calls, [])

    def test_neg_a_remote_that_changes_at_the_adoption_is_not_read(self) -> None:  # CDX-N6PUSHFIT1 F2
        """Another claim may have come in between the look and the adoption."""
        self.land()
        other, none = "claim_open_other_remote: ", "claim_open_no_remote: "
        for after, reason in ((m.PINNED_REMOTE, other), (str(self.remote) + "x", other), (None, none), ("", none)):
            with self.subTest(after=after):
                self.open_claim()

                def adopt(sha: str, remote: str, after: object = after) -> bool:
                    self.claims.remotes[sha] = after
                    return True

                with mock.patch.object(self.claims, "adopt", adopt):
                    self.assertEqual(self.act().reason[:len(reason)], reason)
                self.assertEqual((self.claims.held, self.claims.released, self.claims.done, self.rec.calls, m._OURS),
                                 ({self.sha}, [], set(), [], set()))

    def test_the_claim_records_the_remote_as_the_gate_names_it(self) -> None:  # F5
        self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(self.claims.remotes, {self.sha: str(self.remote)})
        odd = type("P", (type(Path()),), {})(self.remote)
        for remote, name in ((self.remote, str(self.remote)), (m.PINNED_REMOTE, m.PINNED_REMOTE), (None, None),
                             (str(self.remote), None), (Path("remote.git"), None), (Path("//host/share/r.git"), None),
                             (type("S", (str,), {})(m.PINNED_REMOTE), None), (m.PINNED_REMOTE + "/", None), (odd, None)):
            with self.subTest(remote=remote):
                self.assertEqual(m._remote_id(remote), name)

    def test_neg_another_remote_never_frees_a_claim(self) -> None:  # F5
        """The first remote has the sha; the second one does not, or has it too."""
        self.land()
        other = self.seeded(self.root / "other.git")
        for there in (False, True):
            if there:
                self.git("push", "-q", str(other), f"{self.sha}:refs/heads/main")
                self.pack(other)
            for asked in (other, m.PINNED_REMOTE):
                with self.subTest(there=there, asked=asked):
                    self.open_claim()
                    self.assertEqual(self.act(remote=asked), Act(
                        "refused", "claim_open_other_remote: the claim was made for another remote; ask with that one", self.sha))
                    self.assertEqual((self.claims.held, self.claims.released, self.rec.calls), ({self.sha}, [], []))
                    self.assertEqual(self.claims.remotes, {self.sha: str(self.remote)})
                    self.assertEqual(self.act(), Act("pushed", "found on remote main after a restart", self.sha))

    def test_neg_the_pinned_remote_settles_no_open_claim_from_here(self) -> None:
        self.open_claim()
        self.claims.remotes[self.sha] = m.PINNED_REMOTE
        self.assertEqual(self.act(remote=m.PINNED_REMOTE),
                         Act("refused", "claim_open: remote main unreadable: GitUnavailable", self.sha))
        self.assertEqual((self.claims.held, self.claims.released, self.rec.calls), ({self.sha}, [], []))

    def test_neg_a_claim_without_a_remote_is_never_freed(self) -> None:  # F5
        """Nor settled, whether the sha is on the asked remote or not."""
        want = Act("refused", "claim_open_no_remote: the claim names no remote; a person must check and settle it", self.sha)
        for landed in (False, True):
            if landed:
                self.land()
            for left in (None, "", b"x", self.remote, type("S", (str,), {})(self.remote)):
                with self.subTest(landed=landed, left=left):
                    self.open_claim()
                    self.claims.remotes[self.sha] = left
                    for _ in range(2):  # asking again changes nothing
                        self.assertEqual(self.act(), want)
                        self.assertEqual((self.claims.held, self.claims.released, self.rec.calls), ({self.sha}, [], []))
                    self.assertNotIn("\n", want.reason)

    def test_neg_store_that_cannot_tell_the_remote(self) -> None:  # F5
        self.open_claim()
        with mock.patch.object(self.claims, "remote_of", side_effect=OSError("disk")):
            self.assertEqual(self.act(), Act("refused", "claim_failed", self.sha))
        self.assertEqual((self.claims.held, self.claims.released, self.rec.calls, m._OURS), ({self.sha}, [], [], set()))
        self.claims = Claims()
        with mock.patch.object(self.claims, "remote_of", None):
            self.assertEqual(self.act(), Act("refused", "claim_failed", self.sha))
        self.assertEqual((self.claims.held, self.rec.calls), (set(), []))  # never taken without a way back

    def test_neg_second_caller_while_the_open_claim_is_read(self) -> None:
        self.land()
        self.open_claim()
        inner: list[Act] = []
        other = Rec(temp_git(self.root))

        def hook(args: tuple[str, ...]) -> None:
            worker = threading.Thread(target=lambda: inner.append(self.act(git=other)))
            worker.start()
            worker.join(HANG)

        self.rec.hook = hook
        self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(inner, [Act("refused", "already_claimed", self.sha)] * 5)
        self.assertEqual((other.calls, self.claims.released), ([], []))

    def test_neg_claim_just_taken_is_not_read_as_abandoned(self) -> None:
        """Between the store's yes and our mark no second caller may see the sha as nobody's."""
        got: list[Act] = []
        lock, other = WatchedLock(), Rec(temp_git(self.root))
        take = self.claims.claim

        def second() -> None:
            try:
                got.append(self.act(git=other))
            finally:
                lock.moved.set()  # a caller the lock did not stop ends the wait below too

        worker = threading.Thread(target=second)

        def claim(sha: str, *remote: object) -> object:
            answer = take(sha, *remote)
            if threading.current_thread() is not worker:
                lock.log.append("claim")
                worker.start()
                lock.moved.wait(HANG)
                lock.log.append(f"{lock.waits} waiting, {len(got)} through")
            return answer

        with mock.patch.object(self.claims, "claim", claim), mock.patch.object(m, "_LOCK", lock), \
                mock.patch.object(m, "_OURS", Marks(lock.log)):
            self.assertEqual(self.act().outcome, "pushed")
            worker.join(HANG)
            self.assertFalse(worker.is_alive())
        self.assertEqual(lock.log, ["lock", "claim", "1 waiting, 0 through", "mark", "unlock", "lock", "unlock"])
        self.assertEqual(got, [Act("refused", "already_claimed", self.sha)])
        self.assertEqual((other.calls, self.claims.released), ([], []))

    def test_neg_store_that_raises_while_an_open_claim_is_freed(self) -> None:
        self.open_claim()
        with mock.patch.object(self.claims, "release", side_effect=OSError("disk")):
            got = self.act()
        self.assertEqual(got, Act("refused", "release_failed: not on remote main after a restart", self.sha))
        self.assertEqual(self.act(), Act("refused", "already_claimed", self.sha))
        self.assertEqual((self.claims.held, self.rec.pushes()), ({self.sha}, []))

    def test_refused_push_leaves_no_mark_behind(self) -> None:
        """A claim another process takes later is not ours, so it can still be settled."""
        self.assertEqual(self.act(approval=None).outcome, "refused")
        self.assertEqual((m._OURS, self.claims.held), (set(), set()))

    def test_neg_facts_reach_the_gate(self) -> None:
        for facts, reason in ((None, "facts are missing or not a dict"),
                              (self.facts(pause=True), "facts: pause is set"),
                              (self.facts(train_start=self.sha), "facts: train_start is not the remote main")):
            with self.subTest(reason=reason):
                self.claims = Claims()
                self.refused_and_free(self.act(facts=facts), reason)
        with self.assertRaises(TypeError):
            act(self.sha, lambda g: True, self.claims, git=self.rec, repo=self.work,  # type: ignore[call-arg]
                remote=self.remote, approval_name=None, approval=None, author_lane=None,
                ci_state=mock.Mock(), now=mock.Mock())

    def test_neg_foreign_claim_owner_refuses(self) -> None:
        self.land()  # even though main already holds the sha: the owner reports that, not this process
        for answer in (False, None, 1, 0, "True", []):
            with self.subTest(answer=answer):
                self.open_claim()
                with mock.patch.object(self.claims, "adopt", return_value=answer):
                    got = self.act()
                self.assertEqual(got, Act("refused", "claim_open_owner: another process may still work on this sha",
                                          self.sha))
                self.assertEqual((self.claims.held, self.claims.released, self.claims.done), ({self.sha}, [], set()))
                self.assertEqual(self.rec.calls, [])
        with self.subTest("a live owner"):
            self.open_claim()
            self.claims.alive.add(self.sha)
            self.assertRegex(self.act().reason, r"\Aclaim_open_owner: ")
            self.claims.alive.clear()  # it ended: the next call may take over
            self.assertEqual(self.act(), Act("pushed", "found on remote main after a restart", self.sha))
        with self.subTest("raises"):
            self.open_claim()
            with mock.patch.object(self.claims, "adopt", side_effect=OSError("disk")):
                self.assertEqual(self.act(), Act("refused", "claim_failed", self.sha))
            self.assertEqual((self.claims.held, self.rec.calls), ({self.sha}, []))
        with self.subTest("the owner records its push just before it lets go"):
            self.open_claim()

            def adopt(sha: str, remote: str) -> bool:
                self.claims.settle(sha)
                return False

            with mock.patch.object(self.claims, "adopt", adopt):
                self.assertEqual(self.act(), Act("refused", "already_settled: recorded as standing on remote main",
                                                 self.sha))
            self.assertEqual(self.rec.calls, [])

    def test_a_settled_claim_is_recorded(self) -> None:
        settled = Act("refused", "already_settled: recorded as standing on remote main", self.sha)
        self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual((self.claims.done, self.claims.held), ({self.sha}, {self.sha}))
        for _ in range(2):
            self.restart()
            self.rec.calls.clear()
            self.assertEqual(self.act(), settled)
            self.assertEqual((self.rec.calls, self.claims.held, self.claims.released), ([], {self.sha}, []))
        with self.subTest("found after a restart"):
            self.open_claim()
            self.assertEqual(self.act().reason, "found on remote main after a restart")
            self.assertEqual(self.claims.done, {self.sha})
            self.restart()
            self.assertEqual(self.act(), settled)

    def test_neg_an_unclear_settled_answer_is_not_read_as_open(self) -> None:
        self.land()
        for answer in (None, 1, 0, "x", "", OSError("disk")):
            with self.subTest(answer=answer):
                self.open_claim()
                with mock.patch.object(self.claims, "settled", side_effect=[answer]):
                    self.assertEqual(self.act(), Act("refused", "claim_failed", self.sha))
                self.assertEqual((self.claims.held, self.claims.done, self.rec.calls), ({self.sha}, set(), []))

    def test_neg_a_push_that_cannot_be_recorded_is_told_and_not_repeated(self) -> None:
        with mock.patch.object(self.claims, "settle", side_effect=OSError("disk")):
            self.assertEqual(self.act(), Act("pushed", "settle_failed: key 1 and key 2 held", self.sha))
            self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))
            self.restart()
            self.assertEqual(self.act(), Act("pushed", "settle_failed: found on remote main after a restart", self.sha))
            self.assertEqual(self.act(), Act("refused", "already_claimed", self.sha))
        self.assertEqual(len(self.rec.pushes()), 1)

    def test_neg_a_tag_or_tree_refuses(self) -> None:
        self.git("tag", "-a", "-m", "t", "v1", self.sha)
        tag, tree = self.git("rev-parse", "v1"), self.git("rev-parse", self.sha + "^{tree}")
        self.pack()
        self.land()
        commit = self.sha
        for kind, sha in (("tag", tag), ("tree", tree)):
            self.assertNotEqual(sha, commit)
            with self.subTest(kind):  # the commit a tag names is on main; the tag itself never is
                self.sha = sha
                self.open_claim()
                self.sha = commit  # act() below names the object itself; key 1 and the clock need a commit
                self.assertEqual(self.act(candidate=sha),
                                 Act("refused", "claim_open: remote main unreadable: GitUnavailable", sha))
                self.assertEqual((self.claims.held, self.claims.released, self.claims.done), ({sha}, [], set()))
                self.assertEqual(self.rec.pushes(), [])
            with self.subTest(kind + " as a new candidate"):
                self.claims, self.rec.calls = Claims(), []
                m._OURS.clear()
                self.assertEqual(self.act(candidate=sha).outcome, "refused")
                self.assertEqual((self.claims.held, self.rec.pushes()), (set(), []))

    def test_neg_a_shallow_source_refuses(self) -> None:
        cut = self.root / "cut"
        self.git("clone", "-q", "--no-local", "--depth", "1", "-b", "cand", self.work.as_uri(), str(cut), cwd=self.root)
        self.assertTrue((cut / ".git" / "shallow").is_file())
        self.pack(cut)
        read = ("rev-parse", "--verify", "--quiet", self.sha + "^{commit}")
        for run in (temp_git(self.root), pinned_git(self.root)):
            with mock.patch.object(m, "_spawn_owned") as spawn:
                with self.assertRaisesRegex(GitUnavailable, r"\Athe source is a shallow clone\Z"):
                    run(cut, *read)
                spawn.assert_not_called()
        got = self.act(repo=cut)
        self.assertEqual((got.outcome, self.claims.held, self.rec.pushes()), ("refused", set(), []))
        self.land()
        self.open_claim()  # cut history could deny a sha that landed, and that would free the claim
        self.assertEqual(self.act(repo=cut),
                         Act("refused", "claim_open: remote main unreadable: GitUnavailable", self.sha))
        self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))
        self.assertEqual(self.remote_main(), self.sha)


class PinnedPushTests(RepoCase):
    """act with the pinned address. Offline: the process starter is replaced, so no start ever names it.

    ``start`` keeps every start as the runner asked for it. One that names the pinned address is started
    against ``self.remote`` instead, over local files and without the options of the way out.
    """

    URL = "https://github.com/msalihotyam/JARVIS.git"
    OFF = r"\Acalls to the pinned remote are not switched on\Z"

    def setUp(self) -> None:
        super().setUp()
        self.git("config", "remote.origin.url", self.URL)
        self.runner = pinned_git(self.root)  # shut: without the switch
        self.open = pinned_git(self.root, remote_calls=True)
        self.rec = Rec(self.open)
        self.starts: list[tuple[list[str], dict[str, str], Path]] = []
        self.lost: dict[str, tuple[bool, Exception]] = {}  # git command -> does it run first, what comes back
        self.real_start = m._spawn_owned
        self.real_resolve = m.resolve_trusted_executable
        for name, put in (("_spawn_owned", self.start), ("resolve_trusted_executable", self.resolve)):
            patch = mock.patch.object(m, name, put)
            patch.start()
            self.addCleanup(patch.stop)

    def resolve(self, name: str, **how: Any) -> Any:
        """The helper is at its place also on a PC without it; nothing here starts it."""
        if name != "gh":
            return self.real_resolve(name, **how)
        self.assertEqual(how, {"configured": m._GH, "workspace": (self.root,)})
        return mock.Mock(path=m._GH)

    def start(self, argv: list[str], env: dict[str, str], cwd: Path) -> Any:
        self.starts.append((list(argv), dict(env), Path(cwd)))
        if not any("github.com" in part for part in argv):
            self.assertEqual(env["GIT_ALLOW_PROTOCOL"], "file")
            return self.real_start(argv, env, cwd)
        at = 2 + len(m._PINS)
        self.assertEqual(argv[at:at + len(m._WAY_OUT)], list(m._WAY_OUT))
        local = [str(self.remote) if part == self.URL else part for part in argv[:at] + argv[at + len(m._WAY_OUT):]]
        self.assertNotIn("github", " ".join(local).lower())
        runs, answer = self.lost.get(self.verb(argv), (True, None))
        if not runs:
            assert answer is not None
            raise answer
        popen, job = self.real_start(local, {**env, "GIT_ALLOW_PROTOCOL": "file"}, cwd)
        if answer is None:
            return popen, job
        popen.communicate(timeout=HANG)
        m.owned_process._kernel32.CloseHandle(ctypes.c_void_p(job))
        raise answer

    def verb(self, argv: list[str]) -> str:
        """The git command of a start: the first word after ``--git-dir=``."""
        return argv[next(i for i, part in enumerate(argv) if part.startswith("--git-dir=")) + 1]

    def out(self) -> list[tuple[list[str], dict[str, str], Path]]:
        return [start for start in self.starts if self.URL in start[0]]

    def act(self, **over: Any) -> Act:
        return super().act(**{"remote": self.URL, **over})

    def restart(self) -> None:
        m._OURS.clear()

    def test_neg_one_key_missing_refuses(self) -> None:
        for reason, over in (("key 1 missing", {"approval": None}),
                             ("CI is not success for this sha", {"ci_state": lambda sha, ci: "failure"})):
            with self.subTest(reason):
                self.claims, self.rec.calls = Claims(), []
                self.refused_and_free(self.act(**over), reason)
                self.assertEqual(self.claims.done, set())

    def test_neg_unknown_outcome_is_not_repeated(self) -> None:
        def fails(land: bool, answer: Any) -> Callable[..., tuple[int, str]]:
            def git(cwd: Path, *args: str) -> tuple[int, str]:
                if args[0] != "push":
                    return self.open(cwd, *args)
                if land:
                    self.open(cwd, *args)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            return git

        for land, answer in ((False, (1, "")), (False, GitUnavailable("gone")), (True, (1, "")),
                             (True, GitUnavailable("gone"))):
            with self.subTest(land=land, answer=answer):
                self.git("push", "-q", "-f", str(self.remote), f"{self.base}:refs/heads/main")
                self.claims, self.rec = Claims(), Rec(fails(land, answer))
                self.restart()
                facts = self.facts()
                got = self.act(facts=facts)
                self.assertEqual((got.outcome, got.sha), ("unknown", self.sha))
                self.assertEqual(self.remote_main(), self.sha if land else self.base)
                self.assertEqual(self.act(facts=facts), Act("refused", "already_claimed", self.sha))
                for _ in range(2):  # later processes: the claim stays open for a person
                    self.restart()
                    self.assertEqual(self.act(facts=facts),
                                     Act("refused", "claim_open: remote main unreadable: GitUnavailable", self.sha))
                self.assertEqual((self.claims.held, self.claims.released, self.claims.done), ({self.sha}, [], set()))
                self.assertEqual(len(self.rec.pushes()), 1)

    def test_act_pushes_once_to_the_pinned_address(self) -> None:
        facts = self.facts()
        self.assertEqual(self.act(facts=facts), Act("pushed", "key 1 and key 2 held", self.sha))
        self.assertEqual(self.remote_main(), self.sha)
        sent = ("push", "--no-follow-tags", "--no-recurse-submodules", self.URL, self.sha + "^{commit}:refs/heads/main")
        self.assertEqual(self.rec.pushes(), [sent])
        self.assertEqual(sent[1:], m.push_args(m.PINNED_REMOTE, self.sha))  # the one function both sides use
        self.assertEqual((self.claims.held, self.claims.done, self.claims.remotes),
                         ({self.sha}, {self.sha}, {self.sha: self.URL}))
        read = len(self.rec.calls)
        self.assertEqual(self.act(facts=facts), Act("refused", "already_claimed", self.sha))
        self.restart()
        self.assertEqual(self.act(facts=facts),
                         Act("refused", "already_settled: recorded as standing on remote main", self.sha))
        self.assertEqual(len(self.rec.calls), read)

    def test_neg_the_live_runner_itself_pushes_nothing(self) -> None:
        got = self.act(git=pinned_git(self.root))
        self.assertEqual((got.outcome, got.sha), ("refused", self.sha))
        self.assertEqual((self.remote_main(), self.claims.held, self.out()), (self.base, set(), []))

    def shapes(self) -> tuple[tuple[tuple[str, ...], ...], tuple[tuple[str, ...], ...]]:
        """The three calls to the pinned address, and calls that are none of them."""
        main, spec = "refs/heads/main", self.sha + "^{commit}:refs/heads/main"
        flags = ("--no-follow-tags", "--no-recurse-submodules")
        ours = (("ls-remote", self.URL, main), ("fetch", "--no-tags", self.URL, main), ("push", *flags, self.URL, spec))
        there = str(self.remote)
        foreign = (("ls-remote", there, main), ("fetch", "--no-tags", there, main), ("push", there, f"{self.sha}:{main}"),
                   ("push", *flags, there, spec), ("push", self.URL, spec), ("push", *flags, self.URL, "+" + spec),
                   ("push", *flags, self.URL, f"{self.sha}:{main}"), ("ls-remote", self.URL, "HEAD"),
                   ("fetch", self.URL, main), ("ls-remote", self.URL + "/", main), ("ls-remote", "origin", main),
                   ("config", "--get-regexp", "."), ("config", "remote.origin.url", there), ("gc",), (),
                   ("push", "--force", *flags, self.URL, spec), ("push", *flags, "--tags", self.URL, spec),
                   ("push", *flags, self.URL, spec, main), ("push", *flags, self.URL, f"{self.sha}^{{commit}}:refs/heads/x"),
                   ("fetch", "--no-tags", "--upload-pack=x", self.URL, main), ("ls-remote", self.URL, main, main),
                   *((verb, *flag, url, main) for verb, *flag in (("ls-remote",), ("fetch", "--no-tags")) for url in (
                       self.URL.replace("https", "http"), self.URL.replace("//", "//u:p@"), self.URL[:-4],
                       self.URL.replace("github.com", "github.com.example"), self.URL.upper(), self.URL + "\n",
                       "git@github.com:msalihotyam/JARVIS.git")))
        return ours, foreign

    def refused_at_once(self, run: Any, args: tuple[str, ...], reason: str) -> None:
        """Refused before any git starts; a push is told as not sent."""
        self.starts.clear()
        with self.subTest(args=args):
            with self.assertRaisesRegex(GitUnavailable, reason) as caught:
                run(self.work, *args)
            self.assertIs(type(caught.exception), m.NothingSent if args[:1] == ("push",) else GitUnavailable)
            self.assertEqual(self.starts, [])

    def test_neg_pinned_calls_refused_without_switch(self) -> None:
        shut = [self.runner, *(pinned_git(self.root, remote_calls=almost)  # type: ignore[arg-type]
                               for almost in (False, None, 1, "True", mock.Mock()))]
        for run in shut:
            for args in self.shapes()[0]:
                self.refused_at_once(run, args, self.OFF)
        with mock.patch.dict(os.environ, {"REMOTE_CALLS": "1", "JARVIS_N6_REMOTE_CALLS": "1"}):
            self.refused_at_once(self.runner, self.shapes()[0][0], self.OFF)
        self.assertRaises(TypeError, pinned_git, self.root, True)  # by its name only

    def test_neg_switch_does_not_open_another_remote(self) -> None:
        for run in (self.open, self.runner):
            for args in self.shapes()[1]:
                self.refused_at_once(run, args, r"\Anot a push_main git call\Z")
        self.assertEqual(self.remote_main(), self.base)

    def test_neg_the_temporary_runner_does_not_take_the_pinned_push(self) -> None:
        run = temp_git(self.root)
        for args, reason in ((("push", *m.push_args(self.URL, self.sha)), r"\Anot a push_main git call\Z"),
                             (("push", self.URL, f"{self.sha}:refs/heads/main"), self.OFF),
                             (("fetch", "--no-tags", self.URL, "refs/heads/main"), self.OFF),
                             (("ls-remote", self.URL, "refs/heads/main"), self.OFF)):
            with self.subTest(args=args), mock.patch.object(m, "_spawn_owned") as spawn:
                with self.assertRaisesRegex(GitUnavailable, reason):
                    run(self.work, *args)
                spawn.assert_not_called()

    def test_every_start_is_one_of_the_closed_list(self) -> None:
        """The whole push: nothing starts beside the replaced starter, and what names the address is exactly this."""
        popen, begun, own = subprocess.Popen, [], []
        plain = self.git

        def count(argv: Any, *args: Any, **kw: Any) -> Any:
            begun.append(argv)
            return popen(argv, *args, **kw)

        def git(*args: str, cwd: Path | None = None) -> str:
            own.append(args)  # the test's own look at the repositories
            return plain(*args, cwd=cwd)

        with mock.patch.object(subprocess, "Popen", count), mock.patch.object(self, "git", git):
            self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(len(begun), len(self.starts) + len(own))
        self.assertFalse([argv for argv in begun if "github" in " ".join(map(str, argv)).lower()])

        place = self.work / ".git"
        nowhere, main = place / "HEAD" / "none", "refs/heads/main"
        way = ["http.followRedirects=false", "http.sslVerify=true", "http.sslBackend=schannel", "http.proxy=",
               "http.extraHeader=", "http.emptyAuth=false", "core.askPass=", "credential.helper=",
               "credential.https://github.com.helper=",
               r"credential.https://github.com.helper=!'C:\Program Files\GitHub CLI\gh.exe' auth git-credential",
               f"core.hooksPath={nowhere}"]
        look = ["ls-remote", self.URL, main]
        want = [["fetch", "--no-tags", self.URL, main], look,
                ["push", "--no-follow-tags", "--no-recurse-submodules", self.URL, f"{self.sha}^{{commit}}:{main}"], look]
        self.assertEqual([argv[1:] for argv, _env, _cwd in self.out()],
                         [["--no-pager", *m._PINS, *(x for pin in way for x in ("-c", pin)), f"--git-dir={place}", *args]
                          for args in want])
        local = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
                 "GIT_CEILING_DIRECTORIES": str(self.root), "GIT_NO_REPLACE_OBJECTS": "1", "GIT_ALLOW_PROTOCOL": "file"}
        far = {**local, "GIT_ALLOW_PROTOCOL": "https", "GCM_INTERACTIVE": "never", "HOME": str(nowhere)}
        for argv, env, cwd in self.starts:
            out = self.URL in argv
            forced = {k: v for k, v in env.items() if k.startswith(("GIT_", "GCM_")) or k == "HOME"}
            self.assertEqual((forced, cwd), (far if out else local, place))
            # Names only: a value of this PC never gets into a failure text.
            self.assertLessEqual({k.upper() for k in env} - set(forced), {*trusted_exec._WINDOWS_BASE, "PATH"})
            self.assertEqual(Path(argv[0]).name.lower(), "git.exe")
            self.assertEqual(out, "github" in " ".join(argv).lower())
            self.assertIn(self.verb(argv), {"fetch", "ls-remote", "push"} if out else
                          {"config", "rev-parse", "verify-pack", "show", "merge-base", "diff-tree", "ls-tree",
                           "for-each-ref", "cat-file"})

    def test_neg_poisoned_environment_does_not_reach_a_pinned_call(self) -> None:
        names = ("HTTPS_PROXY", "ALL_PROXY", "GIT_SSL_NO_VERIFY", "GIT_ASKPASS", "SSH_ASKPASS", "GIT_CONFIG_COUNT",
                 "GIT_CONFIG_PARAMETERS", "GIT_TRACE_CURL", "GIT_CURL_VERBOSE", "GH_TOKEN", "GH_HOST", "GIT_DIR",
                 "GH_CONFIG_DIR", "GIT_EXEC_PATH")
        with mock.patch.dict(os.environ, dict.fromkeys(names, "poison")):
            self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(len(self.out()), 4)
        self.assertEqual({k.upper() for _argv, env, _cwd in self.starts for k in env} & set(names), set())

    def test_neg_config_that_moves_the_address_is_refused_by_name(self) -> None:
        secret = "https://user:hunter2@example.invalid/"
        for key, value, told in ((f"url.{secret}.insteadOf", "https://github.com/", "url.insteadof"),
                                 (f"url.{secret}.pushInsteadOf", "https://github.com/", "url.pushinsteadof"),
                                 ("remote.origin.pushurl", secret, "remote.pushurl"),
                                 ("remote.origin.proxy", secret, "remote.proxy"),
                                 ("http.proxy", secret, "http.proxy"),
                                 (f"http.{self.URL}.proxy", secret, "http.proxy"),
                                 ("http.sslVerify", "false", "http.sslverify"),
                                 (f"http.{self.URL}.sslVerify", "false", "http.sslverify"),
                                 (f"http.{self.URL}.extraHeader", "X: hunter2", "http.extraheader"),
                                 ("http.extraHeader", "X: hunter2", "http.extraheader"),
                                 ("credential.helper", "!hunter2", "credential.helper"),
                                 ("include.path", "hunter2", "include.path")):
            with self.subTest(told=told, key=key.partition(".")[0]):
                self.git("config", key, value)
                self.starts.clear()
                for args in self.shapes()[0]:
                    with self.assertRaises(GitUnavailable) as caught:
                        self.open(self.work, *args)
                    self.assertEqual(str(caught.exception), "repository config redirects a remote: " + told)
                    self.assertIs(type(caught.exception), m.NothingSent if args[0] == "push" else GitUnavailable)
                self.claims, self.rec.calls = Claims(), []
                self.refused_and_free(self.act(), "gate error: GitUnavailable")
                self.assertEqual(self.out(), [])
                self.git("config", "--unset", key)

    def test_neg_local_checks_come_before_a_pinned_call(self) -> None:
        loose = self.work / ".git" / "objects" / "ab"
        for make, undo, reason in (
                (loose.mkdir, loose.rmdir, "^loose objects"),
                (lambda: (self.work / ".git" / "commondir").write_text("x"), (self.work / ".git" / "commondir").unlink,
                 "not a whole one"),
                (lambda: (self.work / ".git" / "objects" / "pack" / "x").write_text("x"),
                 (self.work / ".git" / "objects" / "pack" / "x").unlink, "another file than packs")):
            make()
            for args in self.shapes()[0]:
                with self.subTest(reason=reason, args=args[0]), self.assertRaisesRegex(GitUnavailable, reason):
                    self.open(self.work, *args)
            undo()
        with self.assertRaisesRegex(GitUnavailable, "outside the temp root"):
            pinned_git(self.outside, remote_calls=True)(self.work, *self.shapes()[0][0])
        self.assertEqual(self.out(), [])

    def test_neg_no_helper_no_pinned_call(self) -> None:
        for found in (None, mock.Mock(path=r"C:\elsewhere\gh.exe")):
            with self.subTest(found=found), mock.patch.object(
                    m, "resolve_trusted_executable",
                    lambda name, found=found, **how: found if name == "gh" else self.real_resolve(name, **how)):
                for args in self.shapes()[0]:
                    with self.assertRaisesRegex(GitUnavailable, "credential helper .* is not at its place") as caught:
                        self.open(self.work, *args)
                    self.assertIs(type(caught.exception), m.NothingSent if args[0] == "push" else GitUnavailable)
                self.claims, self.rec.calls = Claims(), []
                self.refused_and_free(self.act(), "gate error: GitUnavailable")
        self.assertEqual(self.out(), [])

    def test_neg_an_answer_with_user_info_is_not_kept(self) -> None:
        real, bad = m._spawn, "To https://user:hunter2@github.com/x.git"
        for verb, outcome in (("fetch", "refused"), ("ls-remote", "refused"), ("push", "unknown")):
            def answers(*args: Any, verb: str = verb, **kw: Any) -> tuple[int, str]:
                got = real(*args, **kw)
                return (got[0], bad) if kw.get("out_to_pinned") and args[2][1] == verb else got

            with self.subTest(verb), mock.patch.object(m, "_spawn", answers):
                self.git("push", "-q", "-f", str(self.remote), f"{self.base}:refs/heads/main")
                self.claims = Claims()
                self.restart()
                with self.assertRaises(GitUnavailable) as caught:
                    self.open(self.work, *next(args for args in self.shapes()[0] if args[0] == verb))
                self.assertEqual(str(caught.exception), "git answered with an address that holds user info")
                self.git("push", "-q", "-f", str(self.remote), f"{self.base}:refs/heads/main")
                got = self.act()
                self.assertEqual(got.outcome, outcome)
                self.assertNotIn("hunter2", repr(got) + repr(vars(self.claims)))

    def test_neg_a_lost_answer_of_the_push_is_unknown_and_not_repeated(self) -> None:
        late = subprocess.TimeoutExpired("git", 1)
        for runs, answer in ((False, late), (True, late), (True, m.CheckRefused("job_failed")), (False, OSError("gone"))):
            with self.subTest(runs=runs, answer=type(answer).__name__):
                self.git("push", "-q", "-f", str(self.remote), f"{self.base}:refs/heads/main")
                self.claims, self.lost = Claims(), {"push": (runs, answer)}
                self.starts.clear()
                self.restart()
                facts = self.facts()
                got = self.act(facts=facts)
                self.assertEqual((got.outcome, got.sha), ("unknown", self.sha))
                self.assertIn("push outcome unknown", got.reason)
                self.assertEqual(self.remote_main(), self.sha if runs else self.base)
                self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))
                self.lost = {}
                self.assertEqual(self.act(facts=facts), Act("refused", "already_claimed", self.sha))
                self.assertEqual([self.verb(argv) for argv, _env, _cwd in self.out()].count("push"), 1)

    def test_neg_the_remote_alone_says_that_the_push_landed(self) -> None:
        """Git says 0 for the push, but nothing landed: only the ls-remote after it decides."""
        real = m._spawn

        def silent(*args: Any, **kw: Any) -> tuple[int, str]:
            return (0, "") if kw.get("out_to_pinned") and args[2][1] == "push" else real(*args, **kw)

        with mock.patch.object(m, "_spawn", silent):
            got = self.act()
        self.assertEqual((got.outcome, self.remote_main()), ("unknown", self.base))
        self.assertIn("remote main does not show the approved commit", got.reason)
        self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))

    def test_neg_a_push_process_that_was_not_created_sent_nothing(self) -> None:
        self.lost = {"push": (False, m.CheckRefused("spawn_failed"))}
        got = self.act()
        self.assertEqual((got.outcome, self.remote_main()), ("refused", self.base))
        self.assertEqual((self.claims.held, self.claims.released), (set(), [self.sha]))
        self.lost = {}
        self.assertEqual(self.act().outcome, "pushed")

    def test_neg_the_pinned_push_sends_only_the_approved_commit(self) -> None:
        tree = self.git("rev-parse", self.sha + "^{tree}")
        push = ("push", *m.push_args(self.URL, tree))
        with self.assertRaisesRegex(m.NothingSent, "^the approved sha is not a commit$"):
            self.open(self.work, *push)
        self.git("update-ref", "refs/heads/" + self.sha, self.base)
        with self.assertRaisesRegex(m.NothingSent, "^a ref is named like a commit id$"):
            self.open(self.work, *self.shapes()[0][2])
        self.assertEqual((self.out(), self.remote_main()), ([], self.base))

    def test_the_live_runner_reads_the_source_and_its_config(self) -> None:
        self.assertEqual(self.runner(self.work, "rev-parse", "--verify", "--quiet", self.sha + "^{commit}"),
                         (0, self.sha))
        rc, out = self.runner(self.work, "config", "--includes", "-z", "--get-regexp", m._CONFIG_KEYS)
        self.assertEqual((rc, out.split("\0")[0]), (0, "remote.origin.url\n" + self.URL))


class AcceptanceTests(RepoCase):
    def test_two_keys_push_once_to_temp_remote(self) -> None:
        self.assertEqual(self.act(), Act("pushed", "key 1 and key 2 held", self.sha))
        self.assertEqual(self.remote_main(), self.sha)
        self.assertEqual(len(self.rec.pushes()), 1)
        self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))

    def test_refused_sha_can_be_pushed_when_the_key_arrives(self) -> None:
        self.assertEqual(self.act(approval=None).reason, "key 1 missing")
        self.assertEqual(self.act().outcome, "pushed")

    def test_real_repositories_of_each_form_still_get_the_push(self) -> None:
        plain, inside = self.root / "plain", self.work / "inside.git"
        self.git("init", "-q", "-b", "other", str(plain), cwd=self.root)
        self.git("push", "-q", str(plain), "main:refs/heads/main")
        for remote in (plain, plain / ".git", self.seeded(inside)):
            with self.subTest(remote=remote):
                self.git("update-ref", "refs/heads/main", self.base, cwd=remote)
                self.claims, self.remote = Claims(), remote
                self.assertEqual(self.act().outcome, "pushed")
                self.assertEqual(self.remote_main(), self.sha)

    def test_plain_local_clone_is_refused_and_a_no_local_one_pushes(self) -> None:
        self.sha = self.commit("l.txt", "l\n", pack=False)
        plain, clone = self.root / "plain", self.root / "clone"
        self.git("clone", "-q", "--branch", "cand", str(self.work), str(plain), cwd=self.root)
        with self.assertRaisesRegex(GitUnavailable, "^loose objects: make the source with git clone --no-local$"):
            temp_git(self.root)(plain, "rev-parse", "--verify", "--quiet", f"{self.sha}^{{commit}}")
        self.refused_and_free(self.act(repo=plain), "gate error: GitUnavailable")
        self.git("clone", "-q", "--no-local", "--branch", "cand", str(self.work), str(clone), cwd=self.root)
        self.assertEqual(self.act(repo=clone).outcome, "pushed")
        self.assertEqual(self.remote_main(), self.sha)

    def test_git_gets_only_the_checked_directories(self) -> None:
        seen: list[tuple[list[str], dict[str, str]]] = []
        real = m._spawn_owned

        def spy(argv: list[str], env: dict[str, str], cwd: Path) -> Any:
            seen.append((argv, env))
            return real(argv, env, cwd)

        elsewhere = str(self.seeded(self.outside / "r.git"))
        plain = self.root / "plain"
        self.git("init", "-q", "-b", "other", str(plain), cwd=self.root)
        self.git("push", "-q", str(plain), "main:refs/heads/main")
        poison = {"GIT_DIR": elsewhere, "GIT_COMMON_DIR": elsewhere, "GIT_WORK_TREE": elsewhere,
                  "GIT_OBJECT_DIRECTORY": elsewhere, "GIT_ALTERNATE_OBJECT_DIRECTORIES": elsewhere,
                  "GIT_REFERENCE_BACKEND": "files://" + elsewhere, "GIT_CONFIG_COUNT": "1",
                  "GIT_CONFIG_KEY_0": "url.x.insteadOf", "GIT_CONFIG_VALUE_0": str(plain)}
        run, spec = temp_git(self.root), f"{self.sha}:refs/heads/main"
        with mock.patch.dict(os.environ, poison), mock.patch.object(m, "_spawn_owned", spy):
            self.assertEqual(run(self.work, "push", str(plain), spec)[0], 0)
        self.assertEqual(self.git("rev-parse", "refs/heads/main", cwd=plain), self.sha)
        at = f"--git-dir={self.work / '.git'}"
        argv = next(a for a, _env in seen if "push" in a)
        none = shlex.quote(str(plain / ".git" / "HEAD" / "none"))
        self.assertEqual(argv[-5:], [at, "push", f"--receive-pack=git -c core.hooksPath={none} receive-pack",
                                     str(plain / ".git"), f"{self.sha}^{{commit}}:refs/heads/main"])
        self.assertEqual(seen[-1][0][-4:], [at, "ls-remote", str(plain / ".git"), "refs/heads/main"])
        # A config is read before its repository is trusted, so from no repository at all.
        self.assertEqual([a[a.index("config") - 1] for a, _env in seen if "config" in a],
                         [f"--git-dir={place / 'HEAD' / 'none'}" for place in (self.work / ".git", plain / ".git")])
        self.assertEqual({k for _argv, env in seen for k in env if k.startswith("GIT_")},
                         {"GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT",
                          "GIT_CEILING_DIRECTORIES", "GIT_NO_REPLACE_OBJECTS", "GIT_ALLOW_PROTOCOL"})

    def test_repository_config_and_hooks_do_not_change_the_push(self) -> None:
        envs: list[dict[str, str]] = []
        argvs: list[list[str]] = []
        cwds: list[Path] = []
        real = m._spawn_owned

        def spy(argv: list[str], env: dict[str, str], cwd: Path) -> Any:
            envs.append(env)
            argvs.append(argv)
            cwds.append(cwd)
            return real(argv, env, cwd)

        self.git("tag", "-a", "v1", "-m", "v1")
        self.pack()
        for key, value in (("push.followTags", "true"), ("push.gpgSign", "true"),
                           ("push.recurseSubmodules", "only"), ("log.showSignature", "true")):
            self.git("config", key, value)
        self.git("config", "remote.origin.url", str(self.outside))  # an ordinary named remote is fine
        for place in (self.work / ".git" / "hooks", self.root / "no-hooks"):
            place.mkdir(exist_ok=True)
            (place / "pre-push").write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
            (place / "pre-push").chmod(0o755)
        with mock.patch.object(m, "_spawn_owned", spy):
            self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", cwd=self.remote), "refs/heads/main")
        self.assertEqual({(e["GIT_ALLOW_PROTOCOL"], e["GIT_CONFIG_NOSYSTEM"], e["GIT_CONFIG_GLOBAL"],
                           e["GIT_TERMINAL_PROMPT"], e["GIT_CEILING_DIRECTORIES"]) for e in envs},
                         {("file", "1", "/dev/null", "0", str(self.root))})
        pins = ("maintenance.auto=false", "log.showSignature=false", "push.followTags=false",
                "push.gpgSign=false", "push.recurseSubmodules=no", "fetch.recurseSubmodules=false",
                "fetch.unpackLimit=1", "transfer.unpackLimit=1", "core.commitGraph=false",
                "pack.readReverseIndex=false")
        # HEAD is a regular file, so nothing can exist below it.
        want = [["--no-pager", *(x for pin in (*pins, f"core.hooksPath={cwd / 'HEAD' / 'none'}") for x in ("-c", pin))]
                for cwd in cwds]
        self.assertEqual([a[1:len(want[0]) + 1] for a in argvs], want)
        self.assertEqual(set(cwds), {self.work / ".git", self.remote})
        self.assertTrue(all((cwd / "HEAD").is_file() for cwd in cwds))


    def test_hooks_of_the_remote_do_not_run(self) -> None:
        for remote in (self.remote, self.seeded(self.root / "it's a $r;x.git")):
            with self.subTest(remote=remote.name):
                ran = self.hooked(remote, remote / "hooks")
                self.claims, self.remote = Claims(), remote
                self.assertEqual(self.act().outcome, "pushed")
                self.assertEqual((self.remote_main(), ran()), (self.sha, set()))

    def test_hooks_path_in_the_config_of_the_remote_does_not_run(self) -> None:
        folder = self.outside / "h"
        self.git("config", "core.hooksPath", folder.as_posix(), cwd=self.remote)
        ran = self.hooked(self.remote, folder)
        self.refused_and_free(self.act(), "gate error: GitUnavailable")  # the config check comes first
        self.assertEqual(m._push(self.root, self.work / ".git", self.remote, self.sha, [])[0], 0)
        self.assertEqual((self.remote_main(), ran()), (self.sha, set()))


class NotWiredTests(unittest.TestCase):
    def test_nothing_in_the_app_or_scripts_names_the_module(self) -> None:
        own = Path(m.__file__).resolve()
        files = [p for d in ("jarvis", "scripts") for p in (ROOT / d).rglob("*.py")]
        self.assertIn(own, files)
        self.assertEqual([str(p) for p in files if p != own
                          and "n6_act_push" in p.read_text(encoding="utf-8", errors="replace")],
                         [str(ROOT / "scripts" / "n6_cede.py")])

    def test_module_imports_only_these(self) -> None:
        source = Path(m.__file__).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^\s*(?:from|import)\s+([\w.]+)", source, re.MULTILINE),
                         ["__future__", "ctypes", "os", "re", "shlex", "threading", "collections.abc", "pathlib", "typing",
                          "jarvis", "jarvis.n6_ffrehearse", "jarvis.n6_pushgate", "jarvis.trusted_exec",
                          "jarvis.work_checks"])
        self.assertIsNone(re.search(r"\bopen\(|read_bytes|read_text|write_", source))


if __name__ == "__main__":
    unittest.main()
