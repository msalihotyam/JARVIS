"""N6ACTCI1: one bounded fix lane from a red CI decision (injected everything, not wired)."""

from __future__ import annotations

import ast
import os
import re
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from jarvis import n6_act_ci, n6_cifix
from jarvis.n6_act_ci import Act, act
from jarvis.n6_ci_watch import VERDICTS, CiVerdict

ROOT = Path(__file__).resolve().parents[1]
SHA = "a" * 40
SHA2 = "b" * 40
ID = "tests.test_alpha.AlphaTests.test_one"
CAND = {"event": "int_candidate", "int": "INT94", "sha": SHA}
REC = {"event": "fix_proposed", "int": "INT94", "sha": SHA, "failing": [ID], "chain": 1}


def ci(state: str = "red") -> CiVerdict:
    return CiVerdict(SHA, state, "r", ("shard 1/2",), (ID,))


def decided(state: str = "red", *rows: dict[str, object]) -> n6_cifix.Result:
    """The real decision, so a change of its result shape breaks these tests."""
    return n6_cifix.decide_ci(ci(state), "INT94", "INT94", lambda: [CAND, *rows], ())


def proposed(**over: object) -> n6_cifix.Result:
    """A decision whose record matches its (changed) proposal, so only the proposal can be wrong."""
    proposal: dict[str, Any] = {**(decided().proposal or {}), **over}
    record = {"event": "fix_proposed", **{k: proposal[k] for k in ("int", "sha", "failing", "chain")}}
    return decided()._replace(proposal=proposal, record=record)


class Claims:
    """In-memory claim store with the contract's one-step claim."""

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


class BadClaim(Claims):
    """Takes the sha, then raises or gives an unclear answer."""

    def __init__(self, answer: object) -> None:
        super().__init__()
        self.answer = answer

    def claim(self, sha: str) -> object:
        self.held.add(sha)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class BadRelease(Claims):
    def release(self, sha: str) -> None:
        raise OSError("store")


def own_sources(root: Path) -> list[Path]:
    """The .py files of jarvis/ and scripts/, without any reached through a link or junction."""
    root = root.resolve()
    return [p for top in ("jarvis", "scripts") for p in (root / top).rglob("*.py") if p.resolve() == p]


def imported(source: str) -> list[str]:
    """Every module and "module:name" an import statement names, in any form and at any depth, and each use of
    the names in ``doors``, also as an attribute or as a whole string (a key, a getattr argument)."""
    doors = ("__import__", "__builtins__", "builtins", "eval", "exec", "import_module")
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            found += ["." * node.level + (node.module or "") + ":" + alias.name for alias in node.names]
        elif isinstance(node, ast.Name) and node.id in doors:
            found.append(node.id)
        elif isinstance(node, ast.Attribute) and node.attr in doors:
            found.append("." + node.attr)
        elif isinstance(node, ast.Constant) and node.value in doors:
            found.append(repr(node.value))
    return found


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self.asked: list[str] = []
        self.queued: list[dict[str, Any]] = []
        self.seen: Any = Claims()
        self.answer: object = True

    def yes(self, group: str) -> object:
        self.asked.append(group)
        return group == "R17R18"

    def queue(self, proposal: dict[str, Any]) -> object:
        self.queued.append(proposal)
        return self.answer

    def go(self, decision: object, taken_over: Any = None) -> Act:
        return act(decision, taken_over or self.yes, self.queue, self.seen)

    def none_queued(self, got: Act, outcome: str, reason: str, sha: str = "") -> None:
        self.assertEqual(got, Act(outcome, reason, sha))
        self.assertEqual((self.queued, self.seen.held), ([], set()))


class NegativeTests(_Base):
    def test_neg_not_taken_over_does_nothing(self) -> None:
        for answer in (False, None, 1, "yes", {"group": "R17R18"}):
            with self.subTest(answer=answer):
                self.none_queued(self.go(decided(), lambda _g, a=answer: a),
                                 "nothing", "not_taken_over")
        self.none_queued(self.go(decided(), lambda g: g == "R21"), "nothing", "not_taken_over")

    def test_neg_takeover_check_error_does_nothing(self) -> None:
        def broken(_group: str) -> bool:
            raise OSError("record")

        for check in (broken, "not callable"):
            with self.subTest(check=type(check).__name__):
                self.none_queued(self.go(decided(), check), "refused", "takeover_check_error")

    def test_takeover_lost_after_claim_stops(self) -> None:
        for second in (False, None, 1, "yes", OSError("record")):
            for store, reason in ((Claims(), "takeover_lost"), (BadRelease(), "release_failed")):
                with self.subTest(second=second, reason=reason):
                    self.seen, held = store, []

                    def check(_group: str, a: object = second, to: list[Any] = held) -> object:
                        to.append(set(self.seen.held))
                        if len(to) == 1:
                            return True
                        if isinstance(a, Exception):
                            raise a
                        return a

                    self.assertEqual(self.go(decided(), check), Act("refused", reason, SHA))
                    self.assertEqual(held, [set(), {SHA}])  # the second answer is read after the claim
                    self.assertEqual(self.queued, [])
                    if reason == "takeover_lost":
                        self.assertEqual((store.held, store.released), (set(), [SHA]))
                        self.assertEqual(self.go(decided()).outcome, "queued")  # a later call may act
                        self.queued.clear()

    def test_missing_queue_fix_spends_nothing(self) -> None:
        for bad in (None, "x", 1, True):
            with self.subTest(bad=bad):
                self.seen = BadClaim(True)  # its claim always takes the sha
                self.none_queued(act(decided(), self.yes, bad, self.seen),  # type: ignore[arg-type]
                                 "refused", "queue_fix_not_callable", SHA)
                self.assertEqual(self.seen.released, [])

    def test_record_none_is_not_yes(self) -> None:
        restart = decided("red", REC)  # the row is already in the ledger, so the decision writes none
        self.assertIsNone(restart.record)
        for decision in (restart, restart._replace(proposal={**(restart.proposal or {}), "sha": SHA2})):
            with self.subTest(sha=(decision.proposal or {})["sha"][:1]):
                self.none_queued(self.go(decision), "refused", "bad_record")

    def test_neg_second_fix_for_same_sha_refused(self) -> None:
        self.assertEqual(self.go(decided()).outcome, "queued")
        self.assertEqual(self.go(decided()), Act("refused", "already_claimed", SHA))
        self.assertEqual(self.go(proposed(sha=SHA2)), Act("queued", "queued", SHA2))
        for sha in (SHA, SHA2):
            self.assertEqual(self.go(proposed(sha=sha)), Act("refused", "already_claimed", sha))
        self.assertEqual([p["sha"] for p in self.queued], [SHA, SHA2])
        self.assertEqual((self.seen.held, self.seen.released), ({SHA, SHA2}, []))

    def test_neg_reentry_between_claim_and_queue_gets_no_second_lane(self) -> None:
        inner: list[Act] = []

        def queue(proposal: dict[str, Any]) -> object:
            self.queued.append(proposal)
            inner.append(act(decided(), self.yes, self.queue, self.seen))
            return True

        self.assertEqual(act(decided(), self.yes, queue, self.seen), Act("queued", "queued", SHA))
        self.assertEqual((inner, len(self.queued)), ([Act("refused", "already_claimed", SHA)], 1))

    def test_neg_parallel_callers_get_one_lane(self) -> None:
        inside, leave = threading.Event(), threading.Event()
        first: list[Act] = []

        def slow(proposal: dict[str, Any]) -> object:
            self.queued.append(proposal)
            inside.set()
            leave.wait(60)  # a hang guard, not a measure
            return True

        worker = threading.Thread(
            target=lambda: first.append(act(decided(), self.yes, slow, self.seen)), daemon=True)
        worker.start()
        try:
            self.assertTrue(inside.wait(60))
            self.assertEqual(self.go(decided()), Act("refused", "already_claimed", SHA))
        finally:
            leave.set()
            worker.join(60)
        self.assertEqual((first, len(self.queued)), ([Act("queued", "queued", SHA)], 1))

    def test_neg_unknown_ci_does_nothing(self) -> None:
        for state in ("unknown", "RED", ""):
            with self.subTest(state=state):
                self.none_queued(self.go(ci(state)), "nothing", "ci_unknown")
        self.none_queued(self.go(decided("unknown")), "nothing", "not_proposed")

    def test_neg_queue_failure_is_not_marked_seen(self) -> None:
        self.answer = False
        for _ in range(2):  # an exact False gives the claim back every time
            self.assertEqual(self.go(decided()), Act("refused", "queue_failed", SHA))
            self.assertEqual(self.seen.held, set())
        self.assertEqual(self.seen.released, [SHA, SHA])
        self.answer = True  # a later tick may retry
        self.assertEqual(self.go(decided()), Act("queued", "queued", SHA))
        self.assertEqual(self.seen.held, {SHA})

    def test_neg_unclear_queue_answer_keeps_the_claim(self) -> None:
        for answer in (OSError("after the lane was written"), None, 0, 1, "", "INT94F1"):
            with self.subTest(answer=repr(answer)):
                self.seen, lanes = Claims(), []

                def queue(proposal: dict[str, Any], a: object = answer, to: list[Any] = lanes) -> object:
                    to.append(proposal)
                    if isinstance(a, Exception):
                        raise a
                    return a

                self.assertEqual(act(decided(), self.yes, queue, self.seen),
                                 Act("refused", "queue_unknown", SHA))
                self.assertEqual((self.seen.held, self.seen.released), ({SHA}, []))
                self.assertEqual(act(decided(), self.yes, queue, self.seen),
                                 Act("refused", "already_claimed", SHA))
                self.assertEqual(len(lanes), 1)

    def test_neg_release_failure_is_reported_and_stays_claimed(self) -> None:
        self.seen, self.answer = BadRelease(), False
        self.assertEqual(self.go(decided()), Act("refused", "release_failed", SHA))
        self.assertEqual(self.go(decided()), Act("refused", "already_claimed", SHA))
        self.assertEqual(len(self.queued), 1)

    def test_neg_release_is_for_the_claimed_sha_only(self) -> None:
        def swap(proposal: dict[str, Any]) -> object:
            proposal["sha"] = SHA2
            return False

        self.seen.held.add(SHA2)
        self.assertEqual(act(decided(), self.yes, swap, self.seen), Act("refused", "queue_failed", SHA))
        self.assertEqual((self.seen.held, self.seen.released), ({SHA2}, [SHA]))

    def test_neg_green_and_pending_do_nothing(self) -> None:
        cases = {"green": "ci_green", "pending": "ci_pending", "rerun-pending": "ci_pending",
                 "known-red-only": "ci_known_red_only"}
        self.assertEqual(set(cases) | {"red", "unknown"}, set(VERDICTS))
        for state, reason in cases.items():
            with self.subTest(state=state):
                self.none_queued(self.go(ci(state)), "nothing", reason)
                self.none_queued(self.go(decided(state)), "nothing", "not_proposed")

    def test_neg_bare_red_verdict_refused(self) -> None:
        self.none_queued(self.go(ci()), "refused", "red_without_fix_decision")

    def test_neg_fix_cap_reached_does_nothing(self) -> None:
        rows = [{"event": e, "int": "INT94", "lane": f"INT94F{i}"}
                for i in (1, 2) for e in ("fix_lane", "fix_failed")]
        decision = decided("red", REC, *rows)
        self.assertEqual(decision.reason, "fix_cap_reached")
        self.none_queued(self.go(decision), "nothing", "decision_needed")

    def test_neg_bad_decision_refused(self) -> None:
        class ListDecision(list[Any]):  # right fields, but mutable: not the typed result
            _fields = n6_cifix.Result._fields

        good = decided()
        for bad in (None, "red", tuple(good), good._asdict(), ListDecision(good),
                    good._replace(outcome="PROPOSE"),
                    good._replace(reason="other"), CiVerdict(SHA, [], "r")):  # type: ignore[arg-type]
            with self.subTest(bad=repr(bad)[:60]):
                self.none_queued(self.go(bad), "refused", "bad_decision")

    def test_neg_bad_proposal_refused(self) -> None:
        cases: dict[str, n6_cifix.Result] = {
            "none": decided()._replace(proposal=None),
            "extra_key": proposed(key1="yes"),
            "int_type": proposed(int=94), "int_form": proposed(int="../INT94"),
            "int_other": proposed(int="OTHER"), "int_look_alike": proposed(int="\u0131NT94"),
            "int_long": proposed(int="INT" + "9" * 61),
            "sha_type": proposed(sha=None), "sha_form": proposed(sha="A" * 40),
            "sha_short": proposed(sha="abc"), "sha_tail": proposed(sha="a" * 40 + "\n"),
            "failing_type": proposed(failing=(ID,)), "failing_none": proposed(failing=None),
            "failing_empty": proposed(failing=[]),
            "failing_many": proposed(failing=[f"{ID}_{i:03}" for i in range(n6_act_ci.MAX_IDS + 1)]),
            "id_type": proposed(failing=[ID, 1]), "id_form": proposed(failing=["a; b", ID]),
            "id_tail": proposed(failing=[ID + "; x"]),
            "id_db": proposed(failing=["tests.test_alpha.AlphaTests.Db"]),
            "id_protected_tail": proposed(failing=["tests.test_alpha.Db"]),
            "id_twice": proposed(failing=[ID, ID]), "id_order": proposed(failing=[ID + "b", ID + "a"]),
            "chain_type": proposed(chain=True), "chain_two": proposed(chain=2),
            "note": proposed(note="key1"),
        }
        for name, decision in cases.items():
            with self.subTest(case=name):
                self.none_queued(self.go(decision), "refused", "bad_proposal")

    def test_neg_record_of_another_proposal_refused(self) -> None:
        for name, record in {
            "event": {**REC, "event": "fix_lane"}, "int": {**REC, "int": "INT95"},
            "sha": {**REC, "sha": SHA2}, "failing": {**REC, "failing": [ID + "b"]},
            "chain": {**REC, "chain": 2}, "chain_type": {**REC, "chain": True},
            "extra": {**REC, "note": "x"}, "missing": {k: v for k, v in REC.items() if k != "sha"},
            "empty": {}, "type": [REC], "false": False,
        }.items():
            with self.subTest(case=name):
                self.none_queued(self.go(decided()._replace(record=record)),  # type: ignore[arg-type]
                                 "refused", "bad_record")

    def test_neg_unreadable_seen_store_is_not_unseen(self) -> None:
        for answer in (OSError("store"), None, 1, 0, "yes"):
            with self.subTest(answer=repr(answer)):
                self.seen = BadClaim(answer)
                self.assertEqual(self.go(decided()), Act("refused", "claim_failed", SHA))
                # not released: the claim may be another caller's
                self.assertEqual((self.queued, self.seen.released), ([], []))

    def test_neg_store_that_cannot_mark_refused_before_queueing(self) -> None:
        class ClaimOnly:
            claim = Claims().claim

        class ReleaseOnly:
            release = Claims().release

        for store in (None, set(), frozenset(), [], {}, ClaimOnly(), ReleaseOnly()):
            with self.subTest(store=type(store).__name__):
                self.seen = store
                self.assertEqual(self.go(decided()), Act("refused", "seen_not_writable", SHA))
                self.assertEqual(self.queued, [])


class AcceptanceTests(_Base):
    def test_red_queues_one_fix(self) -> None:
        decision = decided()
        self.assertEqual(self.go(decision), Act("queued", "queued", SHA))
        self.assertEqual(self.queued, [{"int": "INT94", "sha": SHA, "failing": [ID], "chain": 1,
                                        "note": "no key1, cannot start a chain"}])
        self.assertEqual((self.seen.held, self.asked), ({SHA}, ["R17R18", "R17R18"]))
        self.queued[0]["failing"].append("x")  # the queue gets its own copy
        self.assertEqual(decision, decided())

    def test_largest_decision_is_accepted(self) -> None:
        full = [f"{ID}_{i:03}" for i in range(n6_cifix.MAX_IDS)]
        self.assertEqual(self.go(proposed(failing=full)).outcome, "queued")

    def test_restart_with_the_ledger_row_queues(self) -> None:
        decision = decided("red", REC)._replace(record=dict(REC))  # the caller puts the ledger's row there
        self.assertEqual(self.go(decision), Act("queued", "queued", SHA))

    def test_forms_match_the_decision_module(self) -> None:
        self.assertEqual((n6_act_ci._TEST_ID.pattern, n6_act_ci._PROTECTED_TAIL),
                         (n6_cifix._TEST_ID.pattern, n6_cifix._PROTECTED_TAIL))
        for name in ("INT94", "int94", "Int_a-b", "INT" + "9" * 60, "INT", "OTHER", "INT94 ", "INT94.", "INT94\n",
                     "INT.4", "\u0131NT94", "\u0130NT94", "INT\u0661", "INT\u212a", ""):
            with self.subTest(name=ascii(name)):
                self.assertEqual(n6_act_ci._INT.fullmatch(name) is not None,
                                 # a proposal carries the name already stripped
                                 n6_cifix.int_key(name) is not None and name == name.strip().rstrip(" ."))

    def test_limits_match_the_decision_module(self) -> None:
        self.assertEqual((n6_act_ci.MAX_IDS, n6_act_ci.CHAIN, n6_act_ci.NOTE),
                         (n6_cifix.MAX_IDS, n6_cifix.CHAIN, n6_cifix.NOTE))


class NotWiredTests(unittest.TestCase):
    def test_nothing_in_the_app_or_scripts_names_the_module(self) -> None:
        own, files = Path(n6_act_ci.__file__).resolve(), own_sources(ROOT)
        self.assertIn(own, files)
        self.assertTrue(any(p.parent.name == "scripts" for p in files))
        hits = [p.relative_to(ROOT).as_posix() for p in files
                if p != own and "n6_act_ci" in p.read_text(encoding="utf-8", errors="replace")]
        # only the cede adapter table, which nothing uses (test_n6_cede.test_nothing_uses_it_yet)
        self.assertEqual(hits, ["scripts/n6_cede.py"])

    def test_scan_skips_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for name in ("jarvis", "scripts", "outside"):
                (root / name).mkdir()
                (root / name / "m.py").write_text("", encoding="utf-8")
            target, link = str(root / "outside"), str(root / "scripts" / "linked")
            if os.name == "nt":
                import _winapi
                _winapi.CreateJunction(target, link)
            else:
                os.symlink(target, link, target_is_directory=True)
            try:
                self.assertTrue(Path(link, "m.py").is_file())
                self.assertEqual(own_sources(root), [root / "jarvis" / "m.py", root / "scripts" / "m.py"])
            finally:
                (os.rmdir if os.name == "nt" else os.unlink)(link)


class ImportGuardTests(unittest.TestCase):
    def test_every_import_form_is_seen(self) -> None:
        for source, want in (("import re, socket", ["re", "socket"]), ("import re; import socket", ["re", "socket"]),
                             ("def f():\n    import socket as s", ["socket"]),
                             ("from socket import (\n    a, b)", ["socket:a", "socket:b"]),
                             ("from . import x", [".:x"]), ("from ..a import x", ["..a:x"]),
                             ("if x: from socket import *", ["socket:*"]),
                             ("from typing import __builtins__ as b\nb['__import__']('socket')",
                              ["typing:__builtins__", "'__import__'"]),
                             ("from typing import sys as s", ["typing:sys"]),
                             ("import re\nre.__builtins__", ["re", ".__builtins__"]),
                             ("getattr(re, '__builtins__')", ["'__builtins__'"]),
                             ("y = __import__('socket')", ["__import__"]),
                             ("exec('import socket')", ["exec"]), ("eval('x')", ["eval"]),
                             ("import importlib as i\ni.import_module('socket')", ["importlib", ".import_module"]),
                             ("sys.modules['builtins']", ["'builtins'"]), ("# import socket\ns = 'import socket'", [])):
            with self.subTest(source=source):
                self.assertEqual(imported(source), want)

    def test_module_imports_only_these(self) -> None:
        source = Path(n6_act_ci.__file__).read_text(encoding="utf-8")
        self.assertEqual(imported(source),
                         ["__future__:annotations", "re", "collections.abc:Callable", "typing:Any",
                          "typing:NamedTuple", "jarvis.n6_ci_watch:CiVerdict"])
        self.assertIsNone(re.search(r"\bopen\(", source))


if __name__ == "__main__":
    unittest.main()
