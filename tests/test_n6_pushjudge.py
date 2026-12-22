"""N6PUSHREC1: the push candidate judge and the receipt it records (temp folders only)."""

from __future__ import annotations

import ast
import json
import os
import stat
import subprocess
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from jarvis import n6_pushjudge as m
from tests.adversarial import HOSTILE_JSON, HOSTILE_NUMBERS, HOSTILE_TEXT, deep_json, each

SHA, MAIN, OTHER = "a" * 40, "b" * 40, "c" * 40
CI = "n6-x"
COMMITTED = 1_766_000_000
AT = "2025-12-18T00:00:00Z"
NOW = 1_766_100_000.0
BLOB, ZERO = b"1" * 40, b"0" * 40


def _junction(target: Path, link: Path) -> None:
    if os.name == "nt":
        import _winapi  # junction: no symlink privilege needed

        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link)


def git_bytes(*paths: str) -> tuple[bytes, bytes]:
    """The raw diff-tree and ls-tree bytes of a commit that adds ``paths``."""
    raw = [p.encode("utf-8") for p in paths]
    return (b"".join(b":000000 100644 %s %s A\0%s\0" % (ZERO, BLOB, p) for p in raw),
            b"".join(b"100644 blob %s\t%s\0" % (BLOB, p) for p in raw))


def ff_receipt(root: Path, sha: str) -> str | None:
    """The checks of ``_ff_receipt`` in scripts/n6_shadow_run.py at 19d82c6 (not on this base yet)."""
    path = root / "build" / "n6" / "ffpush" / f"{sha}.json"
    reparse = stat.FILE_ATTRIBUTE_REPARSE_POINT
    for folder in (root / "build", root / "build" / "n6", path.parent):
        st = os.lstat(folder)
        if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & reparse:
            return None
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & reparse \
            or st.st_nlink != 1 or st.st_size > 1024:
        return None
    receipt = json.loads(path.read_bytes().decode("ascii"))
    if type(receipt) is not dict or receipt.get("sha") != sha or receipt.get("status") not in ("pass", "refused"):
        return None
    return receipt["status"]


class _Case(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(os.path.realpath(tmp.name))
        self.root = self.top / "root"
        self.inbox = self.root / "keys"
        self.receipts = self.root / "build" / "n6" / "ffpush"
        self.inbox.mkdir(parents=True)
        self.receipts.parent.mkdir(parents=True)
        self.facts = {"sha": SHA, "main": MAIN, "author_lane": "AUTHOR1", "commit_time": COMMITTED,
                      "fast_forward": True, "schema_main": [m.SCHEMA_LINE], "schema_candidate": [m.SCHEMA_LINE]}
        self.row = {"ts": "2025-12-18T00:01:00Z", "event": "ci_result", "lane": "INT9", "sha": SHA,
                    "result": "success", "url": None}
        diff, tree = git_bytes("jarvis/a.py")
        self.candidate = m.Candidate(SHA, MAIN, CI, self.row, diff, tree)
        self.key1_path = self.inbox / f"push-{SHA}-{CI}"
        self.key2_path = self.inbox / f"key2-{SHA}.json"
        self.key1()
        self.key2()

    def key1(self, lane: str = "REVIEW1", by: str = "by=conveyor", at: str = AT) -> None:
        self.key1_path.write_text(
            f"KEY1 v1 sha={SHA} ci=ci/{CI} lane={lane} {by} checks=tests,lint at={at}\nbody\n",
            encoding="utf-8", newline="\n")

    def key2(self, **changed: object) -> None:
        self.key2_path.write_text(json.dumps({**self.facts, **changed}), encoding="utf-8")

    def judge(self, candidate: object = None, now=lambda: NOW, **folders: Path) -> m.Outcome:
        at = {"root": self.root, "inbox": self.inbox, "receipts": self.receipts, **folders}
        return m.judge_push(at["root"], at["inbox"], at["receipts"], candidate or self.candidate, now)

    def recorded(self, reason: str, candidate: object = None, now=lambda: NOW) -> None:
        """The refusal ``reason`` was recorded as a refused receipt; the receipt is then cleared."""
        self.assertEqual(self.judge(candidate, now), m.Outcome("refused", reason, True))
        self.assertEqual(ff_receipt(self.root, SHA), "refused")
        (self.receipts / f"{SHA}.json").unlink()

    def unrecorded(self, reason: str, candidate: object = None, **folders: Path) -> None:
        self.assertEqual(self.judge(candidate, **folders), m.Outcome("refused", reason, False))
        self.assertEqual([p for p in self.top.rglob("*.json") if p != self.key2_path], [])


class JudgeRefusalTests(_Case):
    def test_neg_missing_key_not_pass(self) -> None:
        self.key1_path.unlink()
        self.recorded("key 1 missing")
        self.key1()
        self.key2_path.unlink()
        self.recorded("key 2 missing")

    def test_neg_self_review_not_pass(self) -> None:
        self.key1(lane="AUTHOR1")
        self.recorded("key 1 lane is the author lane: a lane cannot approve its own commit")

    def test_neg_never_list_path_not_pass(self) -> None:
        self.key1(by="by=manual reason=reviewed by Salih")  # not even the manual key opens this one
        diff, tree = git_bytes("uv.lock")
        out = self.judge(replace(self.candidate, diff=diff, tree=tree))
        self.assertEqual((out.status, out.written), ("refused", True))
        self.assertRegex(out.reason, r"^path check: .*uv\.lock")

    def test_neg_guard_path_needs_the_manual_key(self) -> None:
        diff, tree = git_bytes("scripts/conveyor.py")
        candidate = replace(self.candidate, diff=diff, tree=tree)
        out = self.judge(candidate)
        self.assertEqual((out.status, out.written), ("refused", True))
        self.assertRegex(out.reason, r"^needs Salih's manual key 1: .*scripts/conveyor\.py")
        (self.receipts / f"{SHA}.json").unlink()
        self.key1(by="by=manual reason=reviewed by Salih")
        self.assertEqual(self.judge(candidate).status, "pass")

    def test_neg_unreadable_paths_not_pass(self) -> None:
        for diff, tree in ((b"", b""), (None, None), (b"junk", b"junk"), ("text", "text")):
            with self.subTest(diff=diff):
                out = self.judge(replace(self.candidate, diff=diff, tree=tree))
                self.assertEqual((out.status, out.written), ("refused", True))
                self.assertRegex(out.reason, "^path check: ")
                (self.receipts / f"{SHA}.json").unlink()

    def test_neg_ci_other_than_success_not_pass(self) -> None:
        for result in ("failure", "cancelled", "Success", "success ", "", None, True, 1, ["success"]):
            with self.subTest(result=result):
                self.recorded("CI is not success for this sha",
                              replace(self.candidate, ci_row={**self.row, "result": result}))

    def test_neg_ci_result_must_be_a_plain_string(self) -> None:
        class Yes:
            __hash__ = None  # type: ignore[assignment]

            def __ne__(self, other: object) -> bool:
                return False
        self.recorded("CI is not success for this sha",
                      replace(self.candidate, ci_row={**self.row, "result": Yes()}))

    def test_neg_ci_row_of_another_sha_or_event_not_pass(self) -> None:
        for changed in ({"sha": OTHER}, {"sha": None}, {"event": "push"}, {"event": None}):
            with self.subTest(changed=changed):
                self.recorded("CI row is not a result for this sha",
                              replace(self.candidate, ci_row={**self.row, **changed}))

    def test_neg_ci_row_shape_not_pass(self) -> None:
        short = {k: v for k, v in self.row.items() if k != "url"}
        for row in (None, [], "success", {}, short, {**self.row, "extra": 1}, list(self.row)):
            with self.subTest(row=row):
                self.recorded("CI row malformed", replace(self.candidate, ci_row=row))

    def test_neg_ci_name_not_pass(self) -> None:
        for ci in (*HOSTILE_TEXT, "a/b", "../x", "x\n", "", "x" * 201, None, 3):
            with self.subTest(ci=repr(ci)[:40]):
                self.recorded("ci name malformed", replace(self.candidate, ci=ci))

    def test_neg_main_sha_not_pass(self) -> None:
        for main, reason in (("main", "main sha malformed"), (MAIN.upper(), "main sha malformed"),
                             (None, "main sha malformed"), (SHA, "candidate is already remote main")):
            with self.subTest(main=main):
                self.key2(main=main)
                self.recorded(reason, replace(self.candidate, main=main))

    def test_neg_key1_record_not_pass(self) -> None:
        self.key1_path.write_text("ok\n", encoding="utf-8")
        self.recorded("first line is not a KEY1 v1 header (a worker or template key is refused)")
        self.key1(at="2025-02-30T00:00:00Z")
        self.recorded("key 1 at= is not a real time")

    def test_neg_key1_time_not_pass(self) -> None:
        self.recorded("key 1 at= is in the future", now=lambda: COMMITTED)
        self.key2(commit_time=int(NOW))
        self.recorded("key 1 is stale: written before the commit")

    def test_neg_clock_without_a_time_not_pass(self) -> None:
        for value in (True, float("nan"), float("inf"), "1", None):
            with self.subTest(value=value):
                self.recorded("clock gave no time", now=lambda value=value: value)

        def broken() -> object:
            raise RuntimeError("no clock")
        self.recorded("judge error: RuntimeError", now=broken)


class Key2Tests(_Case):
    def test_neg_key2_for_another_commit_not_pass(self) -> None:
        for changed in ({"sha": OTHER}, {"main": OTHER}):
            with self.subTest(changed=changed):
                self.key2(**changed)
                self.recorded("key 2 is for another commit or main")

    def test_neg_key2_author_not_pass(self) -> None:
        for author in ("", "a b", "x" * 81, None, 1, ["AUTHOR1"]):
            with self.subTest(author=author):
                self.key2(author_lane=author)
                self.recorded("author lane malformed")

    def test_neg_key2_commit_time_not_pass(self) -> None:
        def check(value: object) -> None:
            self.key2(commit_time=value)
            self.recorded("commit time unreadable")
        each(self, [v for v in HOSTILE_NUMBERS if v != 10**400] + [-1, 1.5], check)

    def test_neg_key2_not_fast_forward_not_pass(self) -> None:
        for value in (False, None, 1, "true"):
            with self.subTest(value=value):
                self.key2(fast_forward=value)
                self.recorded("not a fast-forward of remote main")

    def test_neg_key2_schema_line_must_stay_10(self) -> None:
        line = m.SCHEMA_LINE
        for side in ("schema_main", "schema_candidate"):
            for value in ([], [line, line], ["SCHEMA_VERSION = 11"], line, None):
                with self.subTest(side=side, value=value):
                    self.key2(**{side: value})
                    self.recorded("not exactly one SCHEMA_VERSION = 10 line in jarvis/memory.py")

    def test_neg_key2_exact_key_set(self) -> None:
        for facts in ({**self.facts, "extra": 1}, {k: v for k, v in self.facts.items() if k != "schema_main"},
                      {}, [], list(self.facts), None, "x"):
            with self.subTest(facts=facts):
                self.key2_path.write_text(json.dumps(facts), encoding="utf-8")
                self.recorded("key 2 malformed")

    def test_neg_key2_hostile_json_not_pass(self) -> None:
        for text in ("", "{", deep_json(), '{"sha": 1, "sha": 2}'):
            with self.subTest(text=text[:20]):
                self.key2_path.write_text(text, encoding="utf-8")
                self.recorded("key 2 unreadable")
        twice = json.dumps(self.facts)[:-1] + ', "fast_forward": true}'
        self.key2_path.write_text(twice, encoding="utf-8")
        self.recorded("key 2 unreadable")
        for text in HOSTILE_JSON:
            with self.subTest(text=text[:20]):
                self.key2_path.write_text(text, encoding="utf-8")
                self.assertEqual(self.judge().status, "refused")
                (self.receipts / f"{SHA}.json").unlink()


class KeyFileTests(_Case):
    """Both key files are written by another process: only a small plain UTF-8 file is read."""

    def both(self):
        for path, what in ((self.key1_path, "key 1"), (self.key2_path, "key 2")):
            with self.subTest(what=what):
                yield path, what
                self.key1_path.unlink(missing_ok=True)
                self.key1()
                self.key2()

    def test_neg_key_file_hard_link_not_pass(self) -> None:
        for path, what in self.both():
            os.link(path, self.top / "second")
            self.recorded(what + " is a link or not a plain file")
            (self.top / "second").unlink()

    def test_neg_key_file_folder_not_pass(self) -> None:
        for path, what in self.both():
            path.unlink()
            path.mkdir()
            self.recorded(what + " is a link or not a plain file")
            path.rmdir()

    def test_neg_key_file_over_cap_not_pass(self) -> None:
        for path, what in self.both():
            size = path.stat().st_size
            with open(path, "ab") as f:  # spaces and body lines stay valid up to the cap
                f.write(b" " * (m.MAX_KEY_FILE_BYTES - size))
            self.assertEqual(self.judge().status, "pass")
            (self.receipts / f"{SHA}.json").unlink()
            with open(path, "ab") as f:
                f.write(b" ")
            self.recorded(what + " is too large")

    def test_neg_key_file_read_is_bounded(self) -> None:
        handle = mock.MagicMock()
        handle.__enter__.return_value.read.return_value = b"x"
        with mock.patch.object(m, "open", return_value=handle, create=True), \
                mock.patch.object(m.os, "fstat", return_value=os.lstat(self.key1_path)):
            self.assertEqual(m._read(self.key1_path, "key 1"), "x")
        handle.__enter__.return_value.read.assert_called_once_with(m.MAX_KEY_FILE_BYTES + 1)

    def test_neg_key_file_not_utf8_not_pass(self) -> None:
        for path, what in self.both():
            with open(path, "ab") as f:
                f.write(b"\xff")
            self.recorded(what + " unreadable")

    def test_neg_key_file_os_error_not_pass(self) -> None:
        with mock.patch.object(m, "open", side_effect=PermissionError, create=True):
            with self.assertRaisesRegex(m._Stop, "^key 1 unreadable$"):
                m._read(self.key1_path, "key 1")

    def test_neg_key_file_swapped_while_opened_not_pass(self) -> None:
        other = os.lstat(self.key1_path)
        with mock.patch.object(m.os, "fstat", return_value=other):
            self.assertEqual(m._read(self.key1_path, "key 1"), self.key1_path.read_text(encoding="utf-8"))
            with self.assertRaisesRegex(m._Stop, "^key 2 changed while it was opened$"):
                m._read(self.key2_path, "key 2")


class ReceiptTests(_Case):
    def test_neg_bad_sha_refused(self) -> None:
        for sha in (*HOSTILE_TEXT, "A" * 40, "a" * 39, "a" * 41, SHA + "\n", "../" + SHA, None, 1, b"a" * 40):
            with self.subTest(sha=repr(sha)[:40]):
                self.unrecorded("candidate sha malformed", replace(self.candidate, sha=sha))
        self.assertFalse(self.receipts.exists())

    def test_neg_existing_receipt_not_overwritten(self) -> None:
        self.key1_path.unlink()
        self.assertEqual(self.judge().status, "refused")
        receipt = self.receipts / f"{SHA}.json"
        first = receipt.read_bytes()
        self.key1()  # the same sha would pass now
        self.assertEqual(self.judge(), m.Outcome("refused", "receipt already exists for this sha", False))
        self.assertEqual(receipt.read_bytes(), first)
        self.assertEqual(os.listdir(self.receipts), [receipt.name])

    def test_neg_receipt_that_appears_while_judging_is_kept(self) -> None:
        receipt = self.receipts / f"{SHA}.json"

        def now() -> float:
            receipt.write_bytes(b"other writer")
            return NOW
        self.assertEqual(self.judge(now=now), m.Outcome("refused", "receipt already exists for this sha", False))
        self.assertEqual(receipt.read_bytes(), b"other writer")

    def test_two_judges_of_one_sha_write_one_receipt(self) -> None:
        barrier, outcomes = threading.Barrier(2), []

        def now() -> float:
            barrier.wait(30)  # both have judged up to here before either writes
            return NOW
        threads = [threading.Thread(target=lambda: outcomes.append(self.judge(now=now))) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
        self.assertEqual(sorted(o.written for o in outcomes), [False, True])
        self.assertEqual(os.listdir(self.receipts), [f"{SHA}.json"])
        self.assertEqual(ff_receipt(self.root, SHA), "pass")

    def test_neg_failed_write_leaves_nothing(self) -> None:
        for name in ("fsync", "link"):
            with self.subTest(name=name), mock.patch.object(m.os, name, side_effect=OSError):
                self.assertEqual(self.judge(), m.Outcome("refused", "receipt failed: OSError", False))
                self.assertEqual(os.listdir(self.receipts), [])

    def test_neg_linked_folder_refused(self) -> None:
        target = self.top / "target"
        for link, folders in (
                (self.receipts, {}),
                (self.root / "build2", {"receipts": self.root / "build2" / "ffpush"}),
                (self.root / "keys2", {"inbox": self.root / "keys2"}),
                (self.root / "keys3", {"inbox": self.root / "keys3" / "keys"}),  # a link above the folder
                (self.top / "root2", {"root": self.top / "root2", "inbox": self.top / "root2" / "keys",
                                      "receipts": self.top / "root2" / "ffpush"})):
            with self.subTest(link=link.name):
                target.mkdir()
                (target / "keys").mkdir()
                _junction(target, link)
                self.unrecorded("folder is a link or not a directory", **folders)
                self.assertEqual(os.listdir(target), ["keys"])  # nothing was made through the link
                os.rmdir(link) if os.name == "nt" else link.unlink()
                (target / "keys").rmdir()
                target.rmdir()

    def test_neg_folder_that_is_a_file_refused(self) -> None:
        plain = self.root / "plain"
        plain.write_bytes(b"")
        self.unrecorded("folder is a link or not a directory", inbox=plain)

    def test_neg_folder_outside_root_refused(self) -> None:
        outside = self.top / "outside"
        outside.mkdir()
        dotted = self.root / ".." / "outside"
        for folders in ({"inbox": outside}, {"receipts": outside / "r"}, {"inbox": dotted}, {"receipts": dotted / "r"}):
            with self.subTest(folders=folders):
                self.unrecorded("folder is outside the root", **folders)
        self.assertEqual(os.listdir(outside), [])

    def test_neg_root_must_be_absolute_and_local(self) -> None:
        with mock.patch.object(m.os, "lstat", side_effect=AssertionError("touched")):
            for root in (Path("rel"), Path("//server/share"), Path("//?/C:/x")):
                with self.subTest(root=str(root)):
                    self.unrecorded("root is not an absolute local path", root=root, inbox=root / "i",
                                    receipts=root / "a" / "r")

    def test_neg_missing_folder_or_wrong_type_never_raises(self) -> None:
        self.unrecorded("receipt failed: FileNotFoundError", inbox=self.root / "absent")
        self.unrecorded("receipt failed: FileNotFoundError", receipts=self.root / "absent" / "r")
        self.assertFalse((self.root / "absent").exists())
        for args in ((None, None, None, None, None), (self.root, "x", 3, self.candidate, None)):
            out = m.judge_push(*args)  # type: ignore[arg-type]
            self.assertEqual((out.status, out.written), ("refused", False))

    def test_neg_no_push_call(self) -> None:
        tree = ast.parse(Path(m.__file__).read_text(encoding="utf-8"))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                modules.add(node.module)
                names |= {a.name for a in node.names}
        self.assertEqual(modules, {
            "__future__", "json", "math", "os", "re", "secrets", "stat", "collections.abc", "dataclasses",
            "pathlib", "typing", "jarvis", "jarvis.n6_ci_watch", "jarvis.n6_ffrehearse", "jarvis.n6_pushgate"})
        self.assertFalse(names & {"push_main", "_push_main", "_run", "Git", "trusted_git", "subprocess", "socket",
                                  "system", "popen", "startfile", "environ", "getenv", "__import__", "eval", "exec"})
        with mock.patch.object(subprocess, "Popen", side_effect=AssertionError("process started")):
            self.assertEqual(self.judge().status, "pass")

    def test_clean_candidate_pass(self) -> None:
        self.assertEqual(self.judge(), m.Outcome("pass", "key 1 and key 2 held", True))
        self.assertEqual(os.listdir(self.receipts), [f"{SHA}.json"])  # no temp file is left

    def test_receipt_read_back_by_ff_inbox_shape(self) -> None:
        self.judge()
        self.assertEqual(json.loads((self.receipts / f"{SHA}.json").read_bytes().decode("ascii")),
                         {"sha": SHA, "status": "pass"})
        self.assertEqual(ff_receipt(self.root, SHA), "pass")
        self.receipts.joinpath(f"{SHA}.json").unlink()
        self.key1_path.unlink()
        self.judge()
        self.assertEqual(ff_receipt(self.root, SHA), "refused")


if __name__ == "__main__":
    unittest.main()
