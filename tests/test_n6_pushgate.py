"""N6ROWG24: two-key main push gate (G24 / R19) against a temp bare remote only."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from jarvis import n6_pushgate as m
from jarvis.n6_ffrehearse import GitUnavailable, sandbox_git
from tests import adversarial

REVIEWER, AUTHOR = "REVIEW1", "AUTHOR1"


class Rec:
    """Records every git argv; ``hook(rec, args)`` runs before the real call."""

    def __init__(self, git, hook=None):
        self.git, self.hook, self.calls = git, hook, []

    def __call__(self, cwd, *args):
        self.calls.append(args)
        if self.hook:
            self.hook(self, args)
        return self.git(cwd, *args)


class GateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.g = sandbox_git(root)
        self.remote, self.repo = root / "remote.git", root / "work"
        self.repo.mkdir()
        self.ok(root, "init", "-q", "--bare", "-b", "main", str(self.remote))
        self.ok(self.repo, "init", "-q", "-b", "main")
        self.write("jarvis/memory.py", "x = 1\nSCHEMA_VERSION = 10\n")
        self.base = self.commit("a.txt", "a\n")
        self.ok(self.repo, "push", "-q", str(self.remote), "main:refs/heads/main")
        self.ok(self.repo, "checkout", "-q", "-b", "cand")
        self.sha = self.commit("b.txt", "b\n")
        self.rec = Rec(self.g)

    # helpers
    def ok(self, cwd, *args):
        rc, out = self.g(cwd, *args)
        self.assertEqual(rc, 0, (args, out))
        return out

    def write(self, rel, text):
        path = self.repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")

    def commit(self, rel, text):
        self.write(rel, text)
        self.ok(self.repo, "add", "-A")
        self.ok(self.repo, "commit", "-q", "-m", rel)
        return self.ok(self.repo, "rev-parse", "HEAD")

    def ct(self, sha):
        return int(self.ok(self.repo, "show", "-s", "--format=%ct", sha))

    def key(self, sha=None, *, at=None, lane=REVIEWER, by="by=conveyor", ci="x"):
        sha = sha or self.sha
        at = self.ct(sha) + 60 if at is None else at
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))
        head = f"KEY1 v1 sha={sha} ci=ci/{ci} lane={lane} {by} checks=tests,lint at={stamp}"
        return f"push-{sha}-{ci}", head.encode("ascii") + b"\nbody\n"

    def run_gate(self, **kw):
        name, record = self.key()
        args = dict(git=self.rec, repo=self.repo, remote=self.remote, candidate="cand",
                    approval_name=name, approval=record, author_lane=AUTHOR,
                    ci_state=lambda sha, ci: "success", now=lambda: self.ct(self.sha) + 120)
        args.update(kw)
        return m.push_main(**args)

    def remote_main(self):
        return self.ok(self.remote, "rev-parse", "refs/heads/main")

    def assert_not_pushed(self, verdict, status, text=""):
        self.assertEqual(verdict.status, status, verdict)
        self.assertIn(text, verdict.reason)
        self.assertIsNone(verdict.sha)
        self.assertNotIn("push", [c[0] for c in self.rec.calls if c])
        self.assertEqual(self.remote_main(), self.base)

    # acceptance: both keys hold -> exactly the approved sha lands on the temp remote main
    def test_pushes_when_both_keys_hold(self):
        verdict = self.run_gate()
        self.assertEqual(verdict, m.Verdict("pushed", "key 1 and key 2 held", self.sha))
        self.assertEqual(self.remote_main(), self.sha)
        last = self.rec.calls[-1]
        self.assertEqual(last, ("push", str(self.remote), self.sha + ":refs/heads/main"))
        self.assertFalse(any("--force" in a or a.startswith("+") for c in self.rec.calls for a in c))

    # key 1 missing
    def test_missing_key_refuses(self):
        self.assert_not_pushed(self.run_gate(approval=None), "refused", "key 1 missing")
        self.assertEqual(self.rec.calls, [])

    # key 1 corrupt: worker/template keys, bad bytes, mismatched name
    def test_corrupt_key1_refuses(self):
        name, good = self.key()
        bad = {
            "worker": b"WORKER v1 lane=AUTHOR1 ok\n",
            "template": good.replace(b"sha=" + self.sha.encode(), b"sha=<sha40>"),
            "not ascii": good.replace(b"tests,lint", b"tests,l\xc3\xafnt"),
            "too long": b"K" * 4096,
            "empty": b"",
            "no reason": good.replace(b"by=conveyor", b"by=manual"),
            "trailing junk": good.replace(b"\nbody", b" extra\nbody"),
        }
        for label, record in bad.items():
            with self.subTest(label):
                self.assert_not_pushed(self.run_gate(approval=record), "refused")
        _, other = self.key(self.base)
        cases = {"sha mismatch": (name, other), "ci mismatch": (name.replace("-x", "-y"), good),
                 "bad name": ("push-" + self.sha, good), "upper sha": (f"push-{self.sha.upper()}-x", good)}
        for label, (n, record) in cases.items():
            with self.subTest(label):
                self.assert_not_pushed(self.run_gate(approval_name=n, approval=record), "refused")
        self.assertEqual(self.rec.calls, [])

    def test_crlf_key1_is_accepted(self):
        name, record = self.key()
        self.assertEqual(self.run_gate(approval=record.replace(b"\n", b"\r\n")).status, "pushed")

    def test_key1_refusal_never_raises_on_hostile_input(self):
        hostile = (*adversarial.HOSTILE_NUMBERS, *adversarial.HOSTILE_TEXT, b"\xff" * 2000, [], {})

        def check(value):
            for args in ((value, b"x"), ("push-" + "a" * 40 + "-x", value)):
                why, header = m.key1_refusal(*args)
                self.assertIsInstance(why, str)
                self.assertIsNone(header)
        adversarial.each(self, hostile, check)

    def test_hostile_arguments_never_push(self):
        hostile = (*adversarial.HOSTILE_NUMBERS, *adversarial.HOSTILE_TEXT, b"", Path("rel"), [])
        for param in ("repo", "remote", "candidate", "approval_name", "approval", "author_lane"):
            def check(value, param=param):
                verdict = self.run_gate(**{param: value})
                self.assertIn(verdict.status, ("refused", "blocked"))
            # "1" is a well-formed lane name, so as author_lane it is not hostile
            values = [v for v in hostile if not (param == "author_lane" and v == "1")]
            with self.subTest(param):
                adversarial.each(self, values, check)
        self.assertNotIn("push", [c[0] for c in self.rec.calls if c])
        self.assertEqual(self.remote_main(), self.base)

    # self-review: a lane cannot approve its own commit
    def test_self_review_refused(self):
        self.assert_not_pushed(self.run_gate(author_lane=REVIEWER), "refused", "own commit")

    # stale key 1: written for an older commit of the candidate
    def test_key_for_older_commit_refused(self):
        name, record = self.key()
        self.commit("c.txt", "c\n")
        self.assert_not_pushed(self.run_gate(approval_name=name, approval=record),
                               "refused", "approves another commit")

    def test_key_written_before_the_commit_refused(self):
        name, record = self.key(at=self.ct(self.sha) - 3600)
        self.assert_not_pushed(self.run_gate(approval_name=name, approval=record),
                               "refused", "written before the commit")

    def test_future_key_refused(self):
        self.assert_not_pushed(self.run_gate(now=lambda: self.ct(self.sha)), "refused", "future")

    def test_impossible_date_refused(self):
        name, record = self.key()
        stamp = record.split(b"at=")[1][:20]
        record = record.replace(stamp, b"2026-02-30T00:00:00Z")
        self.assert_not_pushed(self.run_gate(approval=record), "refused", "not a real time")

    def test_bad_clock_blocks(self):
        def check(value):
            self.assert_not_pushed(self.run_gate(now=lambda: value), "blocked", "clock")
        adversarial.each(self, (True, float("nan"), float("inf"), "1", None), check)

    # temp remote only: never a named, relative or network remote
    def test_named_or_network_remote_refused(self):
        for remote in ("origin", Path("origin"), Path("//server/share/r.git"), str(self.remote)):
            with self.subTest(remote=str(remote)):
                self.assert_not_pushed(self.run_gate(remote=remote), "refused")
        self.assertEqual(self.rec.calls, [])

    # key 2: deterministic checks
    def test_non_fast_forward_blocked(self):
        self.ok(self.repo, "checkout", "-q", "main")
        moved = self.commit("m.txt", "m\n")
        self.ok(self.repo, "push", "-q", str(self.remote), "main:refs/heads/main")
        self.ok(self.repo, "checkout", "-q", "cand")
        verdict = self.run_gate()
        self.assertEqual((verdict.status, verdict.reason), ("blocked", "not a fast-forward of remote main"))
        self.assertEqual(self.remote_main(), moved)
        self.assertNotIn("push", [c[0] for c in self.rec.calls])

    def test_ci_must_be_exactly_success(self):
        seen = []

        def check(value):
            def ci(sha, branch):
                seen.append((sha, branch))
                if value is RuntimeError:
                    raise RuntimeError("ci down")
                return value
            self.assert_not_pushed(self.run_gate(ci_state=ci), "blocked")
        adversarial.each(self, ("failure", "pending", "Success", "success ", None, True, RuntimeError,
                                *adversarial.HOSTILE_TEXT[:4]), check)
        self.assertEqual(set(seen), {(self.sha, "ci/x")})

    def test_never_list_path_blocked(self):
        sha = self.commit("sub/uv.lock", "lock\n")
        name, record = self.key(sha)
        self.assert_not_pushed(self.run_gate(approval_name=name, approval=record),
                               "blocked", "never-list path")

    def test_guard_path_needs_manual_key(self):
        sha = self.commit(".claude/settings.json", "{}\n")
        name, record = self.key(sha)
        self.assert_not_pushed(self.run_gate(approval_name=name, approval=record),
                               "refused", "manual key 1")
        name, record = self.key(sha, by="by=manual reason=reviewed by Salih")
        verdict = self.run_gate(approval_name=name, approval=record)
        self.assertEqual((verdict.status, verdict.sha), ("pushed", sha))

    def test_schema_line_must_stay_10(self):
        for text in ("SCHEMA_VERSION = 11\n", "x = 1\n", "SCHEMA_VERSION = 10\nSCHEMA_VERSION = 10\n"):
            with self.subTest(text=text):
                sha = self.commit("jarvis/memory.py", text)
                name, record = self.key(sha)
                self.assert_not_pushed(self.run_gate(approval_name=name, approval=record),
                                       "blocked", "SCHEMA_VERSION = 10")

    def test_schema_line_checked_at_remote_main_too(self):
        bad = self.commit("jarvis/memory.py", "SCHEMA_VERSION = 11\n")
        self.ok(self.repo, "push", "-q", str(self.remote), "cand:refs/heads/main")
        sha = self.commit("jarvis/memory.py", "x = 1\nSCHEMA_VERSION = 10\n")
        name, record = self.key(sha)
        verdict = self.run_gate(approval_name=name, approval=record)
        self.assertEqual(verdict.status, "blocked", verdict)
        self.assertIn("SCHEMA_VERSION = 10", verdict.reason)
        self.assertEqual(self.remote_main(), bad)

    # race: the candidate ref moves after the checks, before the push
    def test_candidate_moved_before_push_refused(self):
        def hook(rec, args):
            revs = [c for c in rec.calls if c[:1] == ("rev-parse",) and c[-1] == "cand^{commit}"]
            if len(revs) == 2 and not hasattr(rec, "moved"):
                rec.moved = self.commit("late.txt", "late\n")
        self.rec = Rec(self.g, hook)
        self.assert_not_pushed(self.run_gate(), "refused", "candidate changed after the checks")

    # git runner failures fail closed
    def test_runner_failures_block(self):
        def raising(cwd, *args):
            raise GitUnavailable("no git")

        def wrong_type(cwd, *args):
            return "0", b""

        for runner, text in ((raising, "GitUnavailable"), (wrong_type, "wrong type")):
            with self.subTest(text):
                self.assert_not_pushed(self.run_gate(git=runner), "blocked", text)

    def test_push_exception_or_rejection_never_reports_pushed(self):
        for fail in ("raise", "rc"):
            def hook(rec, args, fail=fail):
                if args[0] == "push":
                    if fail == "raise":
                        raise GitUnavailable("timeout")
                    rec.git = lambda cwd, *a: (1, "rejected")
            self.rec = Rec(self.g, hook)
            with self.subTest(fail):
                verdict = self.run_gate()
                self.assertEqual(verdict.status, "blocked")
                self.assertIn("push", verdict.reason)
                self.assertEqual(self.remote_main(), self.base)

    def test_module_starts_no_process_and_reads_no_environment(self):
        source = Path(m.__file__).read_text(encoding="utf-8")
        for word in ("subprocess", "import os", "os.environ", "getenv", "socket", "jarvis.face",
                     "open(", "def heartbeat", "project_folders", "--force"):
            self.assertNotIn(word, source.replace("never ``--force``", ""))


if __name__ == "__main__":
    unittest.main()
