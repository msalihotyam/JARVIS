"""N6ROWG24, N6PUSHREMOTE1: two-key main push gate (G24 / R19) against a temp bare remote only."""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from jarvis import n6_pushgate as m
from jarvis.n6_ffrehearse import GitUnavailable, sandbox_git
from tests import adversarial

REVIEWER, AUTHOR = "REVIEW1", "AUTHOR1"
URL = "https://github.com/msalihotyam/JARVIS.git"  # a literal: a changed constant must fail here
OTHER = "https://github.com/someone-else/JARVIS.git"


class Rec:
    """Records every git argv; ``hook(rec, args)`` runs before the real call."""

    def __init__(self, git, hook=None):
        self.git, self.hook, self.calls = git, hook, []

    def __call__(self, cwd, *args):
        self.calls.append(args)
        if self.hook:
            self.hook(self, args)
        return self.git(cwd, *args)


class GateFixture(unittest.TestCase):
    """The temp repository, its temp bare remote and the helpers; no test of its own."""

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

    def facts(self, **kw):
        return {"train_start": self.remote_main(), "pause": False, "breaker": False,
                "ci_scope": "alone", "ci_branch": "ci/x", **kw}

    def run_gate(self, **kw):
        name, record = self.key()
        args = dict(git=self.rec, repo=self.repo, remote=self.remote, candidate="cand",
                    approval_name=name, approval=record, author_lane=AUTHOR,
                    ci_state=lambda sha, ci: "success", now=lambda: self.ct(self.sha) + 120)
        args.update(kw)
        if "facts" not in args:
            args["facts"] = self.facts()
        return m.push_main(**args)

    def remote_main(self):
        return self.ok(self.remote, "rev-parse", "refs/heads/main")

    def assert_not_pushed(self, verdict, status, text=""):
        self.assertEqual(verdict.status, status, verdict)
        self.assertIn(text, verdict.reason)
        self.assertIsNone(verdict.sha)
        self.assertNotIn("push", [c[0] for c in self.rec.calls if c])
        self.assertEqual(self.remote_main(), self.base)


class GateTest(GateFixture):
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

    # never a named, relative or network remote; the one accepted URL is in PinnedRemoteTests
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

    def test_neg_bad_ci_ref_name_refuses(self):
        for bad in (".x", ".", "x.", "x..y", "..", "x.lock", "x.LOCK", "x.y.Lock"):
            with self.subTest(bad):  # key 1's name, its record and the facts agree, so only the name is wrong
                name, record = self.key(ci=bad)
                rec = Rec(self.g)
                self.assertEqual(self.run_gate(git=rec, approval_name=name, approval=record,
                                               facts=self.facts(ci_branch="ci/" + bad)),
                                 m.Verdict("refused", "ci branch is not a name git takes"))
                self.assertEqual((rec.calls, self.remote_main()), ([], self.base))
        name, record = self.key(ci="x.y-1.locks")
        self.assertEqual(self.run_gate(approval_name=name, approval=record,
                                       facts=self.facts(ci_branch="ci/x.y-1.locks")).status, "pushed")


class _Text(str):
    """Equal to the str it was made from, yet not exactly a str."""


class FactsTests(GateFixture):
    """What only the caller knows: every fact is required, exact and clear, or nothing is pushed."""

    def refuse(self, facts, reason, calls=()):
        self.rec.calls.clear()
        verdict = self.run_gate(facts=facts)
        self.assertEqual(verdict, m.Verdict("refused", reason))
        self.assert_not_pushed(verdict, "refused")
        self.assertEqual([c[0] for c in self.rec.calls], list(calls))

    def test_neg_gate_without_facts(self):
        name, record = self.key()
        with self.assertRaisesRegex(TypeError, "'facts'"):
            m.push_main(self.rec, self.repo, self.remote, "cand", name, record, AUTHOR,
                        lambda sha, ci: "success", lambda: self.ct(self.sha) + 120)

        class Dict(dict):
            pass
        for bad in (None, True, "alone", [], list(self.facts().items()), Dict(self.facts())):
            with self.subTest(repr(bad)):
                self.refuse(bad, "facts are missing or not a dict")
        for key in m.FACT_KEYS:
            with self.subTest(missing=key):
                facts = self.facts()
                del facts[key]
                self.refuse(facts, f"facts: {key} is missing")
        for extra in ("force", 1, None):
            with self.subTest(extra=extra):
                self.refuse({**self.facts(), extra: False}, "facts: a key the gate does not know")
        for key in m.FACT_KEYS:  # CDX F8: a name that only equals the fact's
            with self.subTest(subclass=key):
                facts = {_Text(k) if k == key else k: v for k, v in self.facts().items()}
                self.refuse(facts, "facts: a key the gate does not know")
        self.refuse({}, "facts: train_start is missing")
        self.assertEqual(self.run_gate().status, "pushed")  # the same call with every fact goes through

    def test_neg_stale_train_start(self):
        for bad in (None, 0, b"a" * 40, "", self.base[:12], self.base.upper() + " ", self.base + "\n", "main"):
            with self.subTest(repr(bad)):
                self.refuse(self.facts(train_start=bad), "facts: train_start is not a full sha")
        asked = []
        for stale in ("0" * 40, self.sha):
            with self.subTest(stale):
                self.refuse(self.facts(train_start=stale), "facts: train_start is not the remote main",
                            ("rev-parse", "show", "fetch", "rev-parse", "merge-base"))
        # another train landed first: this one was built on the old main, even though it fast-forwards again
        old = self.base
        self.ok(self.repo, "push", "-q", str(self.remote), f"{self.sha}:refs/heads/main")
        top = self.base = self.sha
        self.sha = self.commit("c.txt", "c\n")
        name, record = self.key()
        verdict = self.run_gate(facts=self.facts(train_start=old),
                                ci_state=lambda *a: asked.append(a) or "success")
        self.assertEqual(verdict, m.Verdict("refused", "facts: train_start is not the remote main"))
        self.assertEqual((self.remote_main(), asked), (top, []))
        self.assertEqual(self.run_gate(approval_name=name, approval=record).status, "pushed")

    def test_neg_pause_or_breaker(self):
        for key in ("pause", "breaker"):
            self.refuse(self.facts(**{key: True}), f"facts: {key} is set")
            for bad in (None, 0, 1, "", "False", "no", []):
                with self.subTest(key=key, bad=bad):
                    self.refuse(self.facts(**{key: bad}), f"facts: {key} is not True or False")

    def test_neg_stacked_ci(self):
        self.refuse(self.facts(ci_scope="stacked"),
                    "facts: ci_scope is stacked: the CI result is not of this candidate alone")
        for bad in (None, True, "", "Alone", "alone ", "success", ["alone"], b"alone", _Text("alone")):
            with self.subTest(repr(bad)):
                self.refuse(self.facts(ci_scope=bad), "facts: ci_scope is not alone or stacked")

    def test_neg_foreign_branch(self):
        for bad in (None, True, "", "x", "ci/y", "ci/X", "ci/x ", "origin/ci/x", "refs/heads/ci/x", ["ci/x"], b"ci/x",
                    _Text("ci/x")):
            with self.subTest(repr(bad)):
                self.refuse(self.facts(ci_branch=bad), "facts: ci_branch is not the branch key 1 names")
        name, record = self.key(ci="y")  # key 1 names another branch than the lane pushed
        self.assertEqual(self.run_gate(approval_name=name, approval=record),
                         m.Verdict("refused", "facts: ci_branch is not the branch key 1 names"))
        self.assertEqual(self.remote_main(), self.base)


class PinnedRemoteTests(GateFixture):
    """The one accepted URL. Config is real git config; fetch and push always go to the temp remote."""

    def setUp(self):
        super().setUp()
        self.config = self.repo / ".git" / "config"
        self.plain = self.config.read_text(encoding="utf-8")
        self.set_config()
        self.rec = Rec(self.offline)

    # none takes a value or names a remote; --force is here so that a gate that forces reaches git and fails its tests
    OFFLINE_FLAGS = frozenset(("--no-tags", "--no-follow-tags", "--no-recurse-submodules", "--force"))

    def offline(self, cwd, *args):
        """git with the temp remote in place of the target; a shape where git could read another one never runs."""
        if args[0].startswith("-"):  # "-c x=y fetch ..." would hide the verb
            raise AssertionError(f"offline: option before the verb: {args}")
        if args[0] in ("fetch", "push", "ls-remote"):  # exactly: verb, known flags without a value, target, one ref
            *flags, target, ref = args[1:] if len(args) > 2 else ("", "", "-")
            if not self.OFFLINE_FLAGS.issuperset(flags) or target not in (URL, str(self.remote)) or ref.startswith("-"):
                raise AssertionError(f"offline: not a call with one swappable target: {args}")
            args = (args[0], *flags, str(self.remote), ref)
        return self.g(cwd, *args)

    # an extra argument moves the target away from the place offline() swaps: git would contact the real URL
    def test_neg_offline_refuses_any_other_network_shape_before_git(self):
        ran, tmp, ref = [], str(self.remote), "refs/heads/main"
        self.g = lambda cwd, *args: ran.append(args) or (0, "")
        for verb in ("fetch", "push", "ls-remote"):
            for rest in ((URL, ref, "refs/heads/dev"), (URL, URL, ref), (URL, tmp, ref), (tmp, URL, ref),
                         ("--no-tags", URL, ref, ref), (URL, "--no-tags", tmp, ref), ("", URL, ref),
                         (URL, ref, "--no-tags"), (URL, "--no-tags"), ("--repo=" + URL, tmp, ref),
                         ("--repo", URL, tmp, ref), ("--upload-pack", URL, ref), ("--multiple", URL, ref),
                         ("-q", URL, ref), (OTHER, ref), ("origin", ref), (URL,), (ref,), ()):
                with self.subTest(verb=verb, rest=rest):
                    with self.assertRaisesRegex(AssertionError, "^offline: not a call with one swappable target"):
                        self.offline(self.repo, verb, *rest)
                    self.assertEqual(ran, [])
            with self.subTest(verb=verb, rest="option before the verb"):
                with self.assertRaisesRegex(AssertionError, "^offline: option before the verb"):
                    self.offline(self.repo, "-c", "x.y=z", verb, URL, ref)
                self.assertEqual(ran, [])
            for flags in ((), ("--no-tags",), ("--no-follow-tags", "--no-recurse-submodules")):
                for target in (URL, tmp):
                    with self.subTest(verb=verb, flags=flags, target=target):
                        self.offline(self.repo, verb, *flags, target, ref)
                        self.assertEqual(ran.pop(), (verb, *flags, tmp, ref))

    def set_config(self, extra="", *, origin=f"url = {URL}\n"):
        text = self.plain + (f'[remote "origin"]\n{origin}' if origin else "") + extra
        self.config.write_text(text, encoding="utf-8", newline="\n")

    def run_gate(self, **kw):
        return super().run_gate(**{"remote": URL, **kw})

    def assert_config_refused(self, text, status="refused"):
        self.assert_not_pushed(self.run_gate(), status, text)
        self.assertNotIn("fetch", [c[0] for c in self.rec.calls])
        self.assertNotIn("ls-remote", [c[0] for c in self.rec.calls])

    def test_neg_any_other_remote_refused(self):
        class Str(str):
            pass
        others = (OTHER, URL.replace("JARVIS", "OTHER"), URL.replace("https", "http"),
                  URL.replace("https", "ssh"), "git@github.com:msalihotyam/JARVIS.git",
                  URL.replace("//", "//user@"), URL.replace(".com", ".com:443"),
                  URL.replace(".com", ".com.example"), Path(URL), URL.encode(), Str(URL), [URL],
                  str(self.remote), self.remote.as_uri(), Path("//github.com/msalihotyam/JARVIS.git"))
        for remote in others:
            with self.subTest(remote=repr(remote)):
                self.assert_not_pushed(self.run_gate(remote=remote), "refused", "remote")
        self.assertEqual(self.rec.calls, [])

    def test_neg_remote_name_origin_refused(self):
        for remote in ("origin", Path("origin"), "remotes/origin", "."):
            with self.subTest(remote=repr(remote)):
                self.assert_not_pushed(self.run_gate(remote=remote), "refused", "named remote")
        self.assertEqual(self.rec.calls, [])

    def test_neg_same_url_other_case_or_suffix_refused(self):
        for remote in (URL.lower(), URL.upper(), URL.replace("github", "GitHub"), URL + "/",
                       URL.removesuffix(".git"), URL + " ", " " + URL, URL + "\n", URL + "\0",
                       URL + "#x", URL + "?x", URL.replace(".com/", ".com//"), URL.replace("J", "%4A")):
            with self.subTest(remote=repr(remote)):
                self.assert_not_pushed(self.run_gate(remote=remote), "refused", "named remote")
        self.assertEqual(self.rec.calls, [])

    def test_neg_changed_origin_url_refused(self):
        for origin, text in ((f"url = {OTHER}\n", "fetch URL"), (f"url = {URL}/\n", "fetch URL"),
                             (f"url = {URL.lower()}\n", "fetch URL"), ("url\n", "fetch URL"),
                             ("fetch = +refs/heads/*:refs/remotes/origin/*\n", "fetch URL"),
                             (f"url = {URL}\npushurl = {OTHER}\n", "push URL"),
                             (f"url = {URL}\npushurl =\n", "push URL")):
            with self.subTest(origin):
                self.set_config(origin=origin)
                self.assert_config_refused(text)

    def test_neg_no_origin_or_unreadable_config_blocked(self):
        self.set_config(origin="")
        self.assert_config_refused("git config failed", "blocked")

        def failing(cwd, *args):  # a full answer with a failing exit code is no answer
            rc, out = self.offline(cwd, *args)
            return (1 if args[0] == "config" else rc), out
        self.set_config()
        self.rec = Rec(failing)
        self.assert_config_refused("git config failed", "blocked")

    def test_neg_insteadof_rewrite_refused(self):
        for var in ("insteadOf", "pushInsteadOf", "INSTEADOF"):
            for value in (URL, "https://github.com/", "https://"):
                with self.subTest(var=var, value=value):
                    self.set_config(f'[url "{OTHER}"]\n{var} = {value}\n')
                    self.assert_config_refused("rewrites URLs")

    def test_neg_insteadof_in_global_or_included_config_refused(self):
        rewrite = f'[url "{OTHER}"]\ninsteadOf = {URL}\n'
        extra = self.repo.parent / "extra-config"
        extra.write_text(rewrite, encoding="utf-8")
        self.set_config(f'[include]\npath = "{extra.as_posix()}"\n')
        self.assert_config_refused("rewrites URLs")
        self.set_config()
        (self.repo.parent / "empty-config").write_text(rewrite, encoding="utf-8")  # the sandbox's global file
        self.assert_config_refused("rewrites URLs")

    # git looks a URL up as a remote name first, so this section would redirect the push
    def test_neg_remote_named_like_the_url_refused(self):
        for line in (f"url = {OTHER}", f"pushurl = {OTHER}", "mirror = true"):
            with self.subTest(line):
                self.set_config(f'[remote "{URL}"]\n{line}\n')
                self.assert_config_refused("named like the pinned URL")

    def test_neg_follow_tags_refused(self):
        for line in ("followTags = true", "followTags", "followTags = 1", "followTags = on",
                     "followTags = false\nfollowTags = true", "followTags = flase"):
            with self.subTest(line):
                self.set_config(f"[push]\n{line}\n")
                self.assert_config_refused("more than main")

    # "only" makes git push exit 0 and send nothing for this repository; the others can push submodules too
    def test_neg_recurse_submodules_refused(self):
        extras = [f"[push]\nrecurseSubmodules{end}\n" for end in (
            " = only", " = ONLY", " = check", " = on-demand", " = true", "", " = no\nrecurseSubmodules = only")]
        extras += [f"[submodule]\nrecurse{end}\n" for end in (" = true", "", " = 1")]
        for extra in extras:
            with self.subTest(extra):
                self.set_config(extra)
                self.assert_config_refused("submodules")
        self.set_config()
        (self.repo.parent / "empty-config").write_text(extras[0], encoding="utf-8")  # the sandbox's global file
        self.assert_config_refused("submodules")

    def test_config_that_changes_nothing_is_accepted(self):
        for off in ("false", "No", "off", "0", '""'):
            with self.subTest(off):
                self.ok(self.remote, "update-ref", "refs/heads/main", self.base)
                self.set_config(f"[push]\nfollowTags = {off}\nrecurseSubmodules = {off}\n[submodule]\nrecurse = {off}\n"
                                f'[submodule "x"]\nrecurse = true\n[url "{OTHER}"]\ndescription = insteadOf\n')
                self.assertEqual(self.run_gate(), m.Verdict("pushed", "key 1 and key 2 held", self.sha))
                self.assertEqual(self.remote_main(), self.sha)

    # race: the settings come after the last config check; only the flags of the push can answer them
    def test_neg_config_changed_during_push_sends_main_only(self):
        self.ok(self.repo, "tag", "-a", "-m", "t", "v1", self.sha)
        for line in ("recurseSubmodules = only", "followTags = true"):
            def hook(rec, args, line=line):
                if args[0] == "push":
                    self.set_config(f"[push]\n{line}\n")
            with self.subTest(line):
                self.ok(self.remote, "update-ref", "refs/heads/main", self.base)
                self.set_config()
                self.rec = Rec(self.offline, hook)
                self.assertEqual(self.run_gate().status, "pushed")
                self.assertEqual(self.ok(self.remote, "for-each-ref", "--format=%(objectname) %(refname)"),
                                 self.sha + " refs/heads/main")

    # "git push <sha>:<ref>" takes a ref named like the sha before the commit itself
    def test_neg_ref_named_like_the_sha_is_never_pushed(self):
        child = self.commit("c.txt", "c\n")
        self.ok(self.repo, "update-ref", "refs/heads/cand", self.sha)
        for ref in ("refs/tags/" + self.sha, "refs/heads/" + self.sha):
            with self.subTest(ref):
                self.ok(self.remote, "update-ref", "refs/heads/main", self.base)
                self.ok(self.repo, "update-ref", ref, child)
                self.assertEqual(self.run_gate().status, "pushed")
                self.assertEqual(self.remote_main(), self.sha)
                self.ok(self.repo, "update-ref", "-d", ref)

    # git push can exit 0 and send nothing: only the look at remote main can tell
    def test_neg_push_that_sends_nothing_is_never_reported_pushed(self):
        self.rec = Rec(lambda cwd, *args: (0, "") if args[0] == "push" else self.offline(cwd, *args))
        verdict = self.run_gate()
        self.assertEqual(self.remote_main(), self.base)
        self.assertEqual(verdict, m.Verdict(
            "blocked", "push outcome unknown: remote main does not show the approved commit"))

    def test_neg_unconfirmed_push_is_never_reported_pushed(self):
        def answer(verb, rc, out):
            def git(cwd, *args):
                # the ls-remote before the push reads the base and is answered truly
                if args[0] == verb and "push" in [c[0] for c in self.rec.calls]:
                    if rc is None:
                        raise GitUnavailable("timeout")
                    return rc, out
                return self.offline(cwd, *args)
            return git
        line = self.sha + "\trefs/heads/main"
        other = self.base + "\trefs/heads/main"
        for verb, rc, out in (("push", None, ""), ("push", 1, ""), ("push", 128, "rejected"), ("push", 10 ** 5000, ""),
                              ("push", "0", ""), ("ls-remote", None, ""), ("ls-remote", 1, line),
                              ("ls-remote", False, line), ("ls-remote", 0, line.encode()), ("ls-remote", 0, ""),
                              ("ls-remote", 0, other), ("ls-remote", 0, self.sha),
                              ("ls-remote", 0, self.sha + "\trefs/heads/x/refs/heads/main"),
                              ("ls-remote", 0, line + "\n" + other), ("ls-remote", 0, other + "\n" + line)):
            with self.subTest(verb=verb, rc=repr(rc) if rc != 10 ** 5000 else "huge", out=out):
                self.ok(self.remote, "update-ref", "refs/heads/main", self.base)
                self.rec = Rec(answer(verb, rc, out))
                verdict = self.run_gate()
                self.assertEqual((verdict.status, verdict.sha), ("blocked", None))
                self.assertIn("push outcome unknown", verdict.reason)
                self.assertEqual([c[0] for c in self.rec.calls].count("push"), 1)

    # git ls-remote also lists every ref that only ends in the asked name
    def test_remote_ref_that_only_ends_in_main_does_not_hide_the_push(self):
        for ref in ("refs/heads/a/refs/heads/main", "refs/heads/x/refs/heads/main", "refs/x/ş/refs/heads/main"):
            with self.subTest(ref):
                self.ok(self.remote, "update-ref", "refs/heads/main", self.base)
                self.ok(self.remote, "update-ref", ref, self.base)
                self.assertEqual(self.ok(self.remote, "ls-remote", str(self.remote), "refs/heads/main").count("\n"), 1)
                self.assertEqual(self.run_gate(), m.Verdict("pushed", "key 1 and key 2 held", self.sha))
                self.assertEqual(self.remote_main(), self.sha)
                self.ok(self.remote, "update-ref", "-d", ref)

    def confirm(self, *lines):
        """None when this ls-remote answer confirms the push, else (status, reason); no git runs."""
        rec = Rec(lambda cwd, *args: (0, "\n".join(lines)))
        try:
            m._confirm_pushed(rec, self.repo, self.sha)
        except m._Stop as stop:
            return stop.status, stop.reason
        finally:
            self.assertEqual(rec.calls, [("ls-remote", URL, "refs/heads/main")])
        return None

    def test_only_the_exact_main_record_counts(self):
        line = self.sha + "\trefs/heads/main"
        tails = [f"{sha}\t{ref}/refs/heads/main" for sha in (self.base, self.sha)
                 for ref in ("refs", "refs/heads", "refs/tags", "refs/remotes/origin", "refs/heads/refs/heads/main")]
        for lines in ([line], [line, *tails], [*tails, line], [*tails[:3], line, *tails[3:]]):
            with self.subTest(lines=len(lines), at=lines.index(line)):
                self.assertIsNone(self.confirm(*lines))

    def test_neg_no_exact_or_two_exact_or_malformed_records_stay_blocked(self):
        sha, line = self.sha, self.sha + "\trefs/heads/main"
        tail, other = sha + "\trefs/heads/x/refs/heads/main", self.base + "\trefs/heads/main"
        for lines in ((tail,), (tail, tail), (tail, other), (other, tail), (line, line), (line, tail, line),
                      (line, tail, other), (line, ""), ("", line), (line, "", tail), (line, "warning: x"),
                      (line, sha), (line, "\trefs/heads/x/refs/heads/main"), (line, sha + "\t"),
                      (line, sha + "\trefs/heads/dev"), (line, sha + "\tHEAD"), (line, sha + "\tx/refs/heads/main"),
                      (line, sha + "\trefs/heads/xrefs/heads/main"), (line, line + "^{}"), (line, tail + "\r"),
                      (line, sha + "\trefs/heads/a b/refs/heads/main"), (line, line + "\t" + tail),
                      (line, tail[1:]), (line, "0" + tail), (line, tail.replace("\t", " ")),
                      (line, tail.replace("\t", "\t\t")), (line, " " + tail), (tail, line + "\r"), (tail, line + " "),
                      (tail, sha + " refs/heads/main"), (tail, sha + "\trefs/heads/Main"), (tail, sha[:39] + line[40:]),
                      (tail, sha + "\trefs/heads/main/"), (tail, "g" * 40 + "\trefs/heads/main")):
            with self.subTest(lines=[x[-60:] for x in lines]):
                self.assertEqual(self.confirm(*lines), (
                    "blocked", "push outcome unknown: remote main does not show the approved commit"))

    # another fetch in the same worktree writes FETCH_HEAD: the confirmation must not read it
    def test_neg_fetch_head_is_not_the_confirmation(self):
        def git(cwd, *args):
            if args[0] == "push":
                (self.repo / ".git" / "FETCH_HEAD").write_text(self.sha + "\t\tx\n", encoding="utf-8")
                return 0, ""
            return self.offline(cwd, *args)
        self.rec = Rec(git)
        verdict = self.run_gate()
        self.assertEqual(verdict.status, "blocked")
        self.assertEqual(verdict.reason, "push outcome unknown: remote main does not show the approved commit")
        self.assertEqual([c[0] for c in self.rec.calls].count("push"), 1)
        self.assertEqual(self.rec.calls[-2][0], "push")
        self.assertEqual(self.rec.calls[-1], ("ls-remote", URL, "refs/heads/main"))

    # the offline runner swaps the address, so only the recorded argv shows which remote the base came from
    def test_first_ls_remote_asks_the_pinned_address(self):
        self.assertEqual(self.run_gate().status, "pushed")
        verbs = [c[0] for c in self.rec.calls]
        first = verbs.index("ls-remote")
        self.assertLess(first, verbs.index("push"))  # the base read, not the confirmation
        self.assertEqual(self.rec.calls[first], ("ls-remote", URL, "refs/heads/main"))

    def hidden_change(self, rel):
        """A commit with ``rel`` between remote main and a new candidate; -> (it, candidate, its key 1)."""
        hidden = self.commit(rel, "{}\n")
        sha = self.commit("later.txt", "later\n")
        name, record = self.key(sha)
        return hidden, sha, {"approval_name": name, "approval": record}

    # N6PUSHREMOTE1FIX3: a second fetch in the same clone right after the gate's own fetch
    def test_neg_second_fetch_in_between_hides_no_change(self):
        for rel, status, text in ((".claude/settings.json", "refused", "manual key 1"),
                                  ("sub/uv.lock", "blocked", "never-list path")):
            hidden, _, key = self.hidden_change(rel)
            self.ok(self.remote, "fetch", "-q", str(self.repo), "+" + hidden + ":refs/heads/other")

            def hook(rec, args):
                if len(rec.calls) > 1 and rec.calls[-2][0] == "fetch":
                    self.ok(self.repo, "fetch", "--no-tags", str(self.remote), "refs/heads/other")
                    rec.second = self.ok(self.repo, "rev-parse", "FETCH_HEAD")
            with self.subTest(rel):
                self.rec = Rec(self.offline, hook)
                self.assert_not_pushed(self.run_gate(**key), status, text)
                self.assertEqual(self.rec.second, hidden)
            self.ok(self.repo, "checkout", "-q", "-B", "cand", self.sha)

    def test_neg_fetch_head_content_never_sets_the_base(self):
        hidden, sha, key = self.hidden_change(".claude/settings.json")
        for text in (hidden + "\t\tx\n", sha + "\t\tx\n", "", "junk\n", None):
            def hook(rec, args, text=text):
                if args[0] != "fetch" and "fetch" in [c[0] for c in rec.calls]:
                    head = self.repo / ".git" / "FETCH_HEAD"
                    head.unlink(missing_ok=True)
                    if text is not None:
                        head.write_text(text, encoding="utf-8")
            with self.subTest(text):
                self.rec = Rec(self.offline, hook)
                self.assert_not_pushed(self.run_gate(**key), "refused", "manual key 1")
                self.assertIn(("diff-tree", "-r", "-z", "--raw", "--no-renames", self.base, sha), self.rec.calls)

    def before_push(self, rc, out):
        """A runner whose first ls-remote answer is this one; an exception is raised."""
        def git(cwd, *args):
            if args[0] == "ls-remote" and "push" not in [c[0] for c in self.rec.calls]:
                if isinstance(rc, Exception):
                    raise rc
                return rc, out
            return self.offline(cwd, *args)
        return git

    def test_neg_unreadable_base_record_blocks_before_the_push(self):
        line, other = self.base + "\trefs/heads/main", self.sha + "\trefs/heads/main"
        tail = self.base + "\trefs/heads/x/refs/heads/main"
        for rc, out in ((GitUnavailable("timeout"), ""), (1, line), (128, ""), (False, line), (0, line.encode()),
                        (0, ""), (0, self.base), (0, tail), (0, line + "\n" + line), (0, line + "\n" + other),
                        (0, other + "\n" + line), (0, line + "\nwarning: x"), (0, "\n" + line), (0, line + "\r"),
                        (0, line + "^{}"), (0, line.upper()), (0, line[1:]), (0, "FETCH_HEAD\trefs/heads/main")):
            with self.subTest(rc=repr(rc), out=out):
                self.rec = Rec(self.before_push(rc, out))
                verdict = self.run_gate()
                self.assert_not_pushed(verdict, "blocked")
                self.assertNotIn("push", verdict.reason)
                if type(rc) is int and type(out) is str:
                    self.assertEqual(verdict.reason, "remote main could not be read")
                self.assertNotIn("merge-base", [c[0] for c in self.rec.calls])

    # the commit ls-remote names must be here after the fetch, and be a commit
    def test_neg_base_not_available_after_the_fetch_blocks(self):
        tree = self.ok(self.repo, "rev-parse", self.base + "^{tree}")
        self.ok(self.repo, "tag", "-a", "-m", "t", "v1", self.base)
        tag = self.ok(self.repo, "rev-parse", "refs/tags/v1")
        for name, sha in (("missing", "1" * 40), ("zero", "0" * 40), ("tree", tree), ("tag", tag)):
            with self.subTest(name):
                self.rec = Rec(self.before_push(0, sha + "\trefs/heads/main"))
                self.assert_not_pushed(self.run_gate(), "blocked", "not available after the fetch")
                self.assertIn("fetch", [c[0] for c in self.rec.calls])

    def test_base_record_among_refs_that_only_end_in_main(self):
        lines = [f"{self.sha}\trefs/heads/{x}/refs/heads/main" for x in "az"]
        lines.insert(1, self.base + "\trefs/heads/main")
        self.rec = Rec(self.before_push(0, "\n".join(lines)))
        self.assertEqual(self.run_gate(), m.Verdict("pushed", "key 1 and key 2 held", self.sha))

    # race: remote main moves after it was read; the push without --force cannot drop that commit
    def test_neg_remote_main_moved_after_the_read_is_not_overwritten(self):
        self.ok(self.repo, "checkout", "-q", "main")
        moved = self.commit("m.txt", "m\n")
        self.ok(self.repo, "checkout", "-q", "cand")

        def hook(rec, args):
            if args[0] == "merge-base":
                self.ok(self.repo, "push", "-q", str(self.remote), "main:refs/heads/main")
        self.rec = Rec(self.offline, hook)
        self.assertEqual(self.run_gate().status, "blocked")
        self.assertEqual(self.remote_main(), moved)

    # remote main goes back from the hidden commit around the gate's fetch: the whole range is checked
    def test_neg_remote_main_rewound_around_the_fetch_hides_no_change(self):
        hidden, sha, key = self.hidden_change(".claude/settings.json")
        for when in ("fetch", "ls-remote"):
            self.ok(self.repo, "push", "-q", str(self.remote), hidden + ":refs/heads/main")

            def hook(rec, args, when=when):
                if args[0] == when:
                    self.ok(self.remote, "update-ref", "refs/heads/main", self.base)
            with self.subTest(when):
                self.rec = Rec(self.offline, hook)
                facts = self.facts(train_start=self.base)  # the remote main the gate itself reads here
                self.assert_not_pushed(self.run_gate(**key, facts=facts), "refused", "manual key 1")
                self.assertIn(("diff-tree", "-r", "-z", "--raw", "--no-renames", self.base, sha), self.rec.calls)

    def rewind(self, when, target):
        """A runner that sets the temp remote's main to ``target`` just before this git call.

        ``self.push_met`` lists what remote main was when each push started: the proof that the rewind came first.
        """
        self.push_met = []

        def hook(rec, args):
            if args[0] == when and "ls-remote" in [c[0] for c in rec.calls]:
                self.ok(self.remote, "update-ref", "refs/heads/main", target)
            if args[0] == "push":
                self.push_met.append(self.remote_main())
        return Rec(self.offline, hook)

    # N6PUSHREMOTE1FIX4, the accepted limit: remote main goes back after it was read, to an ancestor of what was read
    def test_rewind_to_an_ancestor_pushes_only_what_was_on_main_or_checked(self):
        old = [self.sha, self.commit(".claude/settings.json", "{}\n")]  # on remote main until the rewind
        read = old[-1]
        sha = self.commit("later.txt", "later\n")
        name, record = self.key(sha)
        for when in ("merge-base", "push"):
            with self.subTest(when):
                self.ok(self.repo, "push", "-q", "-f", str(self.remote), read + ":refs/heads/main")
                self.rec = self.rewind(when, self.base)
                verdict = self.run_gate(approval_name=name, approval=record)
                self.assertEqual(verdict, m.Verdict("pushed", "key 1 and key 2 held", sha))
                self.assertEqual(self.push_met, [self.base])
                self.assertEqual(self.remote_main(), sha)
                pushed = self.ok(self.remote, "rev-list", self.push_met[0] + ".." + sha).split()
                checked = self.ok(self.remote, "rev-list", read + ".." + sha).split()
                self.assertEqual(sorted(pushed), sorted(old + checked))
                self.assertEqual(checked, [sha])
                self.assertIn(("diff-tree", "-r", "-z", "--raw", "--no-renames", read, sha), self.rec.calls)

    # the same limit, any other target: git refuses the push, whether this clone knows the side commit or not
    def test_neg_rewind_to_a_side_commit_is_refused_and_not_reported_pushed(self):
        self.ok(self.repo, "checkout", "-q", "main")
        known = self.commit("side.txt", "side\n")
        self.ok(self.repo, "push", "-q", str(self.remote), known + ":refs/heads/side")
        self.ok(self.repo, "checkout", "-q", "cand")
        unknown = self.ok(self.remote, "commit-tree", "-p", self.base, "-m", "s", self.base + "^{tree}")
        self.assertNotEqual(self.g(self.repo, "cat-file", "-e", unknown)[0], 0)
        read = self.sha
        sha = self.commit("later.txt", "later\n")
        name, record = self.key(sha)
        for side in (known, unknown):
            for when in ("merge-base", "push"):
                with self.subTest(when, known=side == known):
                    self.ok(self.repo, "push", "-q", "-f", str(self.remote), read + ":refs/heads/main")
                    self.rec = self.rewind(when, side)
                    verdict = self.run_gate(approval_name=name, approval=record)
                    self.assertEqual(verdict, m.Verdict("blocked", "push outcome unknown: git push failed"))
                    self.assertEqual(self.push_met, [side])
                    self.assertEqual(self.remote_main(), side)

    # the push ran: an answer that cannot be parsed leaves its outcome unknown, it is no plain gate error
    def test_neg_confirmation_that_fails_while_parsed_is_an_unknown_outcome(self):
        real = m._main_record
        for error in (MemoryError, RecursionError, ValueError, type("OddError", (Exception,), {})):
            def parse(out, error=error):
                if "push" in [c[0] for c in self.rec.calls]:
                    raise error("x")
                return real(out)
            with self.subTest(error.__name__), mock.patch.object(m, "_main_record", parse):
                self.ok(self.remote, "update-ref", "refs/heads/main", self.base)
                self.rec = Rec(self.offline)
                self.assertEqual(self.run_gate(), m.Verdict(
                    "blocked", "push outcome unknown: remote main could not be read: " + error.__name__))
                self.assertEqual(self.remote_main(), self.sha)

    def test_neg_second_push_url_refused(self):
        for origin, text in ((f"url = {URL}\npushurl = {URL}\npushurl = {OTHER}\n", "push URL"),
                             (f"url = {URL}\npushurl = {OTHER}\npushurl = {URL}\n", "push URL"),
                             (f"url = {URL}\npushurl = {URL}\npushurl = {URL}\n", "push URL"),
                             (f"url = {URL}\nurl = {OTHER}\n", "fetch URL"),
                             (f"url = {URL}\nurl = {URL}\n", "fetch URL")):
            with self.subTest(origin):
                self.set_config(origin=origin)
                self.assert_config_refused(text)

    # race: the config changes after the first check, before the push
    def test_neg_config_changed_before_push_refused(self):
        def hook(rec, args):
            if args[0] == "ls-tree":
                self.set_config(f'[url "{OTHER}"]\npushInsteadOf = {URL}\n')
        self.rec = Rec(self.offline, hook)
        self.assert_not_pushed(self.run_gate(), "refused", "rewrites URLs")
        self.assertIn("fetch", [c[0] for c in self.rec.calls])

    def test_neg_one_key_refused(self):
        self.assert_not_pushed(self.run_gate(approval=None), "refused", "key 1 missing")
        self.assert_not_pushed(self.run_gate(author_lane=REVIEWER), "refused", "own commit")
        self.assertEqual(self.rec.calls, [])
        self.assert_not_pushed(self.run_gate(ci_state=lambda sha, ci: "pending"), "blocked", "CI is not success")
        sha = self.commit(".claude/settings.json", "{}\n")
        name, record = self.key(sha)
        self.assert_not_pushed(self.run_gate(approval_name=name, approval=record), "refused", "manual key 1")

    def test_neg_non_ff_refused(self):
        self.ok(self.repo, "checkout", "-q", "main")
        moved = self.commit("m.txt", "m\n")
        self.ok(self.repo, "push", "-q", str(self.remote), "main:refs/heads/main")
        self.ok(self.repo, "checkout", "-q", "cand")
        verdict = self.run_gate()
        self.assertEqual((verdict.status, verdict.reason), ("blocked", "not a fast-forward of remote main"))
        self.assertEqual(self.remote_main(), moved)
        self.assertNotIn("push", [c[0] for c in self.rec.calls])

    def test_pinned_remote_accepted_with_two_keys(self):
        self.assertEqual(m.PINNED_REMOTE, URL)
        self.assertEqual(self.run_gate(), m.Verdict("pushed", "key 1 and key 2 held", self.sha))
        self.assertEqual(self.remote_main(), self.sha)
        calls = self.rec.calls
        self.assertEqual(calls[-3][0], "config")
        self.assertEqual(calls[-2:], [("push", "--no-follow-tags", "--no-recurse-submodules", URL,
                                       self.sha + "^{commit}:refs/heads/main"),
                                      ("ls-remote", URL, "refs/heads/main")])  # then only the look at the result
        self.assertIn(("fetch", "--no-tags", URL, "refs/heads/main"), calls)
        self.assertEqual([c[0] for c in calls if c[0] in ("fetch", "ls-remote")], ["fetch", "ls-remote", "ls-remote"])
        self.assertFalse(any("FETCH_HEAD" in a for c in calls for a in c))
        self.assertEqual([c[0] for c in calls].count("push"), 1)
        self.assertFalse(any("--force" in a or a.startswith("+") for c in calls for a in c))

    def test_pinned_remote_accepted_when_the_push_url_is_the_same(self):
        self.set_config('[remote "backup"]\nurl = ' + OTHER + "\n[push]\ndefault = simple\n",
                        origin=f"url = {URL}\npushurl = {URL}\n")
        self.assertEqual(self.run_gate().status, "pushed")

    # the temp rehearsal runner allows no config call, so a local remote must not make one
    def test_local_remote_makes_no_config_call(self):
        self.assertEqual(self.run_gate(remote=self.remote).status, "pushed")
        self.assertNotIn("config", [c[0] for c in self.rec.calls])
        self.assertNotIn("ls-remote", [c[0] for c in self.rec.calls])
        self.assertIn(("rev-parse", "--verify", "--quiet", "FETCH_HEAD^{commit}"), self.rec.calls)


if __name__ == "__main__":
    unittest.main()
