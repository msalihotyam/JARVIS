"""N6ACTPUSH1: one two-key push per sha to a local temp remote (not wired)."""

from __future__ import annotations

import re
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest import mock

from jarvis import n6_act_push as m
from jarvis.n6_act_push import Act, act, temp_git
from jarvis.n6_ffrehearse import GitUnavailable, sandbox_git
from jarvis.n6_pushgate import Verdict
from jarvis.n6_takeover import Takeover, is_taken_over

ROOT = Path(__file__).resolve().parents[1]
HANG = 60.0  # hang guard only, never a measure
SHA = "a" * 40


class Claims:
    """In-memory store with the contract's one-step claim."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.held: set[str] = set()
        self.released: list[str] = []

    def claim(self, sha: str) -> object:
        with self.lock:
            if sha in self.held:
                return False
            self.held.add(sha)
            return True

    def release(self, sha: str) -> None:
        with self.lock:
            self.released.append(sha)
            self.held.remove(sha)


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
        self.base = self.commit("jarvis/memory.py", "x = 1\nSCHEMA_VERSION = 10\n")
        self.git("push", "-q", str(self.remote), "main:refs/heads/main")
        self.git("checkout", "-q", "-b", "cand")
        self.sha = self.commit("b.txt", "b\n")
        self.claims = Claims()
        self.rec = Rec(temp_git(self.root))

    def git(self, *args: str, cwd: Path | None = None) -> str:
        rc, out = self.g(cwd or self.work, *args)
        self.assertEqual(rc, 0, args)
        return out

    def bare(self, path: Path) -> None:
        self.git("init", "-q", "--bare", "-b", "main", str(path), cwd=self.root)

    def commit(self, rel: str, text: str) -> str:
        (self.work / rel).write_text(text, encoding="utf-8", newline="\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", rel)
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
            "now": lambda: now, **over}
        return act(**args)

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
                         ("-c", "x=y", "push", remote, spec), ("push", self.remote, spec)):
                with self.subTest(args=args), self.assertRaisesRegex(GitUnavailable, "not a push_main git call"):
                    run(self.work, *args)
        spawn.assert_not_called()
        # As many arguments as a real call, with an option in the remote's place.
        for args in (("push", "--force", spec), ("push", "--mirror", spec),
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
        self.git("config", "receive.hideRefs", "refs/heads/main", cwd=self.remote)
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
                           (f"remote.{self.remote}.url", str(other))):
            with self.subTest(key=key):
                self.git("config", key, value)
                self.claims = Claims()
                with self.assertRaisesRegex(GitUnavailable, "config redirects a remote"):
                    temp_git(self.root)(self.work, "push", str(self.remote), f"{self.sha}:refs/heads/main")
                self.refused_and_free(self.act(), "gate error: GitUnavailable")
                self.git("config", "--unset", key)

    def test_neg_failed_probe_is_not_an_answer(self) -> None:
        good = (0, str(self.root))
        for answers, reason in (([(128, str(self.root))], "repository is outside"),
                                ([good, (2, "")], "config redirects a remote")):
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


class ClaimTests(unittest.TestCase):
    """The claim rules alone, with a stand-in for push_main."""

    def act(self, claims: object, verdict: Any = None, candidate: object = SHA) -> tuple[Act, mock.Mock]:
        side = verdict if isinstance(verdict, Exception) else None
        with mock.patch.object(m, "push_main", side_effect=side, return_value=verdict) as push:
            got = act(candidate, lambda g: True, claims, git=mock.Mock(), repo=None, remote=None,
                      approval_name=None, approval=None, author_lane=None, ci_state=mock.Mock(), now=mock.Mock())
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
        store = mock.Mock(spec=["claim"])
        for bad in (None, store):
            got, push = self.act(bad)
            self.assertEqual(got, Act("refused", "claim_failed", SHA))
            push.assert_not_called()
        store.claim.assert_not_called()  # never take what cannot be given back

    def test_neg_raise_or_a_push_nobody_saw_keeps_the_claim(self) -> None:
        for verdict, reason in ((RuntimeError("x"), "push_main raised RuntimeError"),
                                (Verdict("pushed", "r", SHA), "r")):
            with self.subTest(verdict=verdict):
                claims = Claims()
                self.assertEqual(self.act(claims, verdict)[0], Act("unknown", reason, SHA))
                self.assertEqual((claims.held, claims.released), ({SHA}, []))

    def test_neg_pushed_answer_for_another_sha_is_unknown(self) -> None:
        def other(git: Any, *rest: object) -> Verdict:
            git(None, "push", "r", "s")
            return Verdict("pushed", "r", "b" * 40)

        claims = Claims()
        with mock.patch.object(m, "push_main", other):
            got = act(SHA, lambda g: True, claims, git=mock.Mock(), repo=None, remote=None, approval_name=None,
                      approval=None, author_lane=None, ci_state=mock.Mock(), now=mock.Mock())
        self.assertEqual((got, claims.held), (Act("unknown", "r", SHA), {SHA}))

    def test_neg_store_that_raises_on_release_keeps_the_sha(self) -> None:
        claims = Claims()
        with mock.patch.object(claims, "release", side_effect=OSError("disk")):
            got = self.act(claims, Verdict("refused", "r"))[0]
        self.assertEqual(got, Act("refused", "release_failed: r", SHA))
        self.assertEqual(self.act(claims)[0], Act("refused", "already_claimed", SHA))


class AcceptanceTests(RepoCase):
    def test_two_keys_push_once_to_temp_remote(self) -> None:
        self.assertEqual(self.act(), Act("pushed", "key 1 and key 2 held", self.sha))
        self.assertEqual(self.remote_main(), self.sha)
        self.assertEqual(len(self.rec.pushes()), 1)
        self.assertEqual((self.claims.held, self.claims.released), ({self.sha}, []))

    def test_refused_sha_can_be_pushed_when_the_key_arrives(self) -> None:
        self.assertEqual(self.act(approval=None).reason, "key 1 missing")
        self.assertEqual(self.act().outcome, "pushed")

    def test_repository_config_and_hooks_do_not_change_the_push(self) -> None:
        envs: list[dict[str, str]] = []
        argvs: list[list[str]] = []
        real = m._spawn_owned

        def spy(argv: list[str], env: dict[str, str], cwd: Path) -> Any:
            envs.append(env)
            argvs.append(argv)
            return real(argv, env, cwd)

        self.git("tag", "-a", "v1", "-m", "v1")
        for key, value in (("push.followTags", "true"), ("push.gpgSign", "true"),
                           ("push.recurseSubmodules", "only"), ("log.showSignature", "true")):
            self.git("config", key, value)
        self.git("config", "remote.origin.url", str(self.outside))  # an ordinary named remote is fine
        hook = self.work / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(exist_ok=True)
        hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        with mock.patch.object(m, "_spawn_owned", spy):
            self.assertEqual(self.act().outcome, "pushed")
        self.assertEqual(self.git("for-each-ref", "--format=%(refname)", cwd=self.remote), "refs/heads/main")
        self.assertEqual({(e["GIT_ALLOW_PROTOCOL"], e["GIT_CONFIG_NOSYSTEM"], e["GIT_CONFIG_GLOBAL"],
                           e["GIT_TERMINAL_PROMPT"], e["GIT_CEILING_DIRECTORIES"]) for e in envs},
                         {("file", "1", "/dev/null", "0", str(self.root))})
        pins = ("maintenance.auto=false", "log.showSignature=false", "push.followTags=false",
                "push.gpgSign=false", "push.recurseSubmodules=no", "fetch.recurseSubmodules=false",
                f"core.hooksPath={self.root / 'no-hooks'}")
        want = ["--no-pager", *(x for pin in pins for x in ("-c", pin))]
        self.assertEqual([a[1:len(want) + 1] for a in argvs], [want] * len(argvs))


class NotWiredTests(unittest.TestCase):
    def test_nothing_in_the_app_or_scripts_names_the_module(self) -> None:
        own = Path(m.__file__).resolve()
        files = [p for d in ("jarvis", "scripts") for p in (ROOT / d).rglob("*.py")]
        self.assertIn(own, files)
        self.assertEqual([str(p) for p in files if p != own
                          and "n6_act_push" in p.read_text(encoding="utf-8", errors="replace")], [])

    def test_module_imports_only_these(self) -> None:
        source = Path(m.__file__).read_text(encoding="utf-8")
        self.assertEqual(re.findall(r"^\s*(?:from|import)\s+([\w.]+)", source, re.MULTILINE),
                         ["__future__", "ctypes", "re", "threading", "collections.abc", "pathlib", "typing",
                          "jarvis", "jarvis.n6_ffrehearse", "jarvis.n6_pushgate", "jarvis.trusted_exec",
                          "jarvis.work_checks"])
        self.assertIsNone(re.search(r"\bopen\(|read_bytes|read_text|write_", source))


if __name__ == "__main__":
    unittest.main()
