"""VERIFYSTAMP1 (K103): a lane commit's verification stamp, checked by the conveyor's chain step."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts import conveyor
import tests.test_conveyor as tc

CMD = "python scripts/test_parallel.py tests.test_x"
GIT_ENV = {**os.environ, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00", "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00"}


class Repo:
    """A real throwaway git repo in TEMP; `cmd` mimics Conveyor.cmd against it (no shell)."""

    def __init__(self, path):
        self.path = path
        self.git("init", "-q")
        (path / "a.txt").write_text("one\n", encoding="utf-8")
        self.git("add", "a.txt")

    def git(self, *args):
        r = subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false", *args],
                           cwd=self.path, env=GIT_ENV, capture_output=True, timeout=60)
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def cmd(self, args, timeout=120):
        r = subprocess.run(list(args), cwd=self.path, env=GIT_ENV, capture_output=True, timeout=timeout)
        return r.returncode, r.stdout.decode("utf-8", "replace")

    def write_tree(self):
        return self.git("write-tree")[1].strip()

    def commit(self, msg, amend=False):
        f = self.path.parent / "msg.txt"
        f.write_bytes(msg.encode("utf-8"))
        rc, out = self.git("commit", "-q", "--allow-empty", "--cleanup=verbatim", *(["--amend"] if amend else []),
                           "-F", str(f))
        assert rc == 0, out
        return self.git("rev-parse", "HEAD")[1].strip()


def stamped(tree, tests=f"{CMD} -> 12 OK", extra=""):
    lines = [f"Verified-Tests: {tests}" if tests is not None else None,
             f"Verified-Tree: {tree}" if tree is not None else None]
    return "feat: x\n\nbody\n\n" + "".join(f"{x}\n" for x in lines if x is not None) + extra \
        + "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\n"


class StampParse(unittest.TestCase):
    """stamp_check over real temp repos: one table of messages, each naming the rule it breaks."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        (Path(d.name) / "r").mkdir()
        self.repo = Repo(Path(d.name) / "r")
        self.tree = self.repo.write_tree()
        self.c = type("C", (), {"cmd": staticmethod(self.repo.cmd)})()

    def check(self, msg):
        return conveyor.Conveyor.stamp_check(self.c, self.repo.commit(msg))

    def test_table(self):
        t = self.tree
        rows = [
            ("good", stamped(t), None),
            ("good, lower-case keys", stamped(t).replace("Verified-T", "verified-t"), None),
            ("tests missing", stamped(t, tests=None), "Verified-Tests trailer missing"),
            ("tree missing", stamped(None), "Verified-Tree trailer missing"),
            ("both missing", "feat: x\n\nbody\n", "Verified-Tests trailer missing"),
            ("duplicate tests", stamped(t, extra=f"Verified-Tests: {CMD} -> 3 OK\n"), "Verified-Tests trailer duplicated"),
            ("duplicate tree", stamped(t, extra=f"Verified-Tree: {t}\n"), "Verified-Tree trailer duplicated"),
            ("N=0", stamped(t, tests=f"{CMD} -> 0 OK"), "N is not a positive int"),
            ("N=x", stamped(t, tests=f"{CMD} -> x OK"), "N is not a positive int"),
            ("N=-3", stamped(t, tests=f"{CMD} -> -3 OK"), "N is not a positive int"),
            ("N unicode digit", stamped(t, tests=f"{CMD} -> ٣ OK"), "N is not a positive int"),
            ("no OK", stamped(t, tests=f"{CMD} -> 12"), "N is not a positive int"),
            ("empty command", stamped(t, tests=" -> 12 OK"), "command text empty"),
            ("no arrow", stamped(t, tests="12 OK"), "command text empty"),
            ("wrong tree", stamped("f" * 40), "Verified-Tree != commit tree"),
            ("short tree", stamped(t[:7]), "Verified-Tree != commit tree"),
            ("not in last paragraph", stamped(t).replace("Co-Authored-By", "\nCo-Authored-By"),
             "Verified-Tests trailer missing"),
        ]
        for name, msg, want in rows:
            with self.subTest(name):
                got = self.check(msg)
                if want is None:
                    self.assertIsNone(got)
                else:
                    self.assertIn(want, got or "")

    def test_amend_after_write_tree_is_caught(self):
        sha = self.repo.commit(stamped(self.tree))
        self.assertIsNone(conveyor.Conveyor.stamp_check(self.c, sha))
        (self.repo.path / "a.txt").write_text("two\n", encoding="utf-8")
        self.repo.git("add", "a.txt")
        amended = self.repo.commit(stamped(self.tree), amend=True)  # same stamp, new tree
        self.assertIn("Verified-Tree != commit tree", conveyor.Conveyor.stamp_check(self.c, amended))

    def test_git_failure_raises_runtime_error_for_chain_walk(self):
        with self.assertRaises(RuntimeError):
            conveyor.Conveyor.stamp_check(self.c, "e" * 40)  # no such commit

    def test_unreadable_or_oversize_message_refused_unparsed(self):
        t = self.tree
        good = stamped(t)
        for name, msg in (("oversize", good + "x" * conveyor.STAMP_MAX), ("nul", good + "\x00"),
                          ("bad bytes", good + "�"), ("not text", None)):
            with self.subTest(name):
                self.assertIn("unreadable or over the size cap", conveyor.stamp_problem(msg, t))
        self.assertIsNone(conveyor.stamp_problem(good, t))


class StampValidate(unittest.TestCase):
    def test_stamp_must_be_a_bool(self):
        s = {"id": "S1", "title": "S1", "model": "sonnet", "effort": "medium", "tier": "T1", "files": ["scripts/a.py"],
             "depends_on": [], "prompt": "build/conveyor/prompts/S1.md"}
        for v in (True, False):
            with self.subTest(v):
                self.assertIsNone(conveyor.validate_slice({**s, "stamp": v}))
        for v in ("yes", 1, 0, None, "true", [True]):
            with self.subTest(repr(v)):
                self.assertEqual(conveyor.validate_slice({**s, "stamp": v}), "bad stamp")
        self.assertIsNone(conveyor.validate_slice(s))


class StampChain(tc.TestChain):
    """The chain step: an opted-in slice's commit is stamp-checked once; others never are."""

    def stamp(self, msg, tree="d" * 40):
        self.git.fail.update({
            self.PIN + ("log", "-1", "--format=%B", self.SHA): (0, msg),
            self.PIN + ("rev-parse", f"{self.SHA}^{{tree}}"): (0, tree + "\n"),
        })

    def logs(self):
        return [a for a in self.git.calls if "--format=%B" in a]

    def test_stamp_bad_refuses_the_step_and_stays_refused(self):
        self.stamp(stamped("f" * 40))
        self.start(stamp=True)
        self.finish("SRC", "PASS", extra=self.PICK)
        self.refused("Verified-Tree != commit tree")
        self.assertFalse(self.prompt("CLREV-SRC").exists())
        self.stamp(stamped("d" * 40))  # a later fix does not unstick a refused step (orchestrator decides)
        self.t += 60
        self.c.pass_once()
        self.refused("Verified-Tree != commit tree")
        self.assertFalse(self.prompt("CLREV-SRC").exists())

    def test_stamp_missing_trailer_names_the_rule(self):
        self.stamp(stamped("d" * 40, tests=None))
        self.start(stamp=True)
        self.finish("SRC", "PASS", extra=self.PICK)
        self.refused("Verified-Tests trailer missing")

    def test_stamp_good_continues_as_today(self):
        self.stamp(stamped("d" * 40))
        self.start(stamp=True)
        self.finish("SRC", "PASS", extra=self.PICK)
        self.assertEqual(self.ids(), ["CLREV-SRC"])
        self.assertTrue(self.prompt("CLREV-SRC").exists())
        self.assertEqual(len(self.logs()), 1)
        self.no_authority()

    def test_stamp_false_or_absent_never_checked(self):
        for kw in ({"stamp": False}, {}):
            with self.subTest(kw):
                self.tearDown()
                self.setUp()
                self.stamp("no trailers at all\n")
                self.start(**kw)
                self.finish("SRC", "PASS", extra=self.PICK)
                self.assertEqual(self.ids(), ["CLREV-SRC"])
                self.assertEqual(self.logs(), [])


for _n in [n for n in dir(StampChain) if n.startswith("test") and not n.startswith("test_stamp")]:
    setattr(StampChain, _n, None)  # inherited TestChain tests run in tests.test_conveyor, not twice


class VerifiedCi(tc.TestCIHandoff):
    """K103 Verified-CI: a green train's CI url lands in its manifest; anything else leaves it absent."""

    def manifest(self, name="INT-TRAIN1", body=None):
        mf = self.base / "trains" / f"{name}.json"
        mf.parent.mkdir(parents=True, exist_ok=True)
        mf.write_bytes(body if body is not None else json.dumps({"start": "x", "slices": ["A"]}).encode("utf-8"))
        return mf

    def read(self, mf):
        return json.loads(mf.read_bytes())

    def test_ci_success_records_verified_ci(self):
        mf = self.manifest()
        self.int_lane("INT-TRAIN1", tc.SHA_A)
        self.pending("INT-TRAIN1", tc.SHA_A)
        self.git.ci(tc.SHA_A)
        self.c.pass_once()
        self.assertEqual(self.lanes()["INT-TRAIN1"]["status"], "GREEN")
        m = self.read(mf)
        self.assertEqual((m["verified_ci"], m["start"], m["slices"]),
                         ("https://github.com/x/y/actions/runs/10", "x", ["A"]))

    def test_ci_failure_leaves_it_absent(self):
        mf = self.manifest()
        self.int_lane("INT-TRAIN1", tc.SHA_A)
        self.pending("INT-TRAIN1", tc.SHA_A)
        self.git.ci(tc.SHA_A, "failure")
        self.git.fail[("gh", "run", "rerun")] = (0, "")
        self.c.pass_once()
        self.t += 60
        self.c.pass_once()
        self.assertNotIn("verified_ci", self.read(mf))

    def test_ci_missing_leaves_it_absent(self):
        mf = self.manifest()
        self.int_lane("INT-TRAIN1", tc.SHA_A)
        self.pending("INT-TRAIN1", tc.SHA_A)
        self.c.pass_once()  # no run yet
        self.assertEqual(self.lanes()["INT-TRAIN1"]["status"], "CI_PENDING")
        self.assertNotIn("verified_ci", self.read(mf))

    def test_direct_refusals_never_raise(self):
        url = "https://github.com/x/y/actions/runs/10"
        good = self.manifest()
        before = good.read_bytes()
        for name, args in (("not a train", ("INT1", url)), ("no url", ("INT-TRAIN1", None)),
                           ("empty url", ("INT-TRAIN1", "")), ("missing file", ("INT-TRAIN2", url))):
            with self.subTest(name):
                self.assertFalse(self.c.train_verified_ci(*args))
        self.assertEqual(good.read_bytes(), before)
        for name, body in (("oversize", b" " * ((1 << 20) + 1) + b"{}"), ("not a dict", b"[1]"),
                           ("bad bytes", b"\xff\xfe{"), ("not json", b"{")):
            with self.subTest(name):
                mf = self.manifest("INT-TRAIN3", body)
                self.assertFalse(self.c.train_verified_ci("INT-TRAIN3", url))
                self.assertEqual(mf.read_bytes(), body)
        self.assertTrue(self.c.train_verified_ci("INT-TRAIN1", url))
        self.assertEqual(self.read(good)["verified_ci"], url)


for _n in [n for n in dir(VerifiedCi) if n.startswith("test") and not n.startswith(("test_ci_", "test_direct_"))]:
    setattr(VerifiedCi, _n, None)


if __name__ == "__main__":
    unittest.main()
