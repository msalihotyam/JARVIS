"""N6ACTCLEAN1: R21 act step removes exactly the planned worktrees, each re-checked just before."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import tracemalloc
import unittest
from collections.abc import Iterator, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest import mock

from jarvis import n6_act_clean as m
from jarvis import n6_cleanup

H = "a" * 40
C1 = "b" * 40
OTHER = "c" * 40


def _junction(target: Path, link: Path) -> None:
    try:
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    except ImportError:
        os.symlink(target, link, target_is_directory=True)


class _Raising(Mapping[str, Any]):
    """An entry that raises on the read of its values."""

    def __getitem__(self, key: str) -> Any:
        raise ValueError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(("lane",))

    def __len__(self) -> int:
        return 1


class _Str(str):
    """Not an exact str: its compare and format could say anything."""


class _RaisingList(list[Any]):
    def __iter__(self) -> Iterator[Any]:
        raise ValueError("no items")


class ActCleanTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "wts"
        self.base.mkdir()
        self.log: list[tuple[str, str]] = []
        self.state: dict[str, dict[str, Any]] = {}
        self.failing: dict[str, Any] = {}  # lane -> what remove answers or raises (default True)
        self.stays: set[str] = set()  # lanes whose folder remove does not delete

    def lane(self, name: str = "L1", **over: Any) -> dict[str, Any]:
        (self.base / name).mkdir(exist_ok=True)
        entry = {"lane": name, "verdict": "remove", "worktree": str(self.base / name),
                 "branch": f"worktree-{name}", "head": H, "commits": None, "on_main": [H]}
        entry.update(over)
        return entry

    def probe(self, worktree: str, branch: str) -> Any:
        self.log.append(("probe", Path(worktree).name))
        found = {"clean": True, "running": False, "branch": branch, "head": H}
        found.update(self.state.get(Path(worktree).name, {}))
        return found

    def remove(self, worktree: str, branch: str) -> Any:
        self.log.append(("remove", f"{Path(worktree).name} {branch}"))
        if Path(worktree).name not in self.stays:
            os.rmdir(worktree)
        answer = self.failing.get(Path(worktree).name, True)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def act(self, plan: Any, taken: Any = None, **kw: Any) -> m.Result:
        kw.setdefault("worktrees", str(self.base))
        return m.act(plan, taken or (lambda g: g == "R21"), self.probe, self.remove, **kw)

    def assertKept(self, entry: dict[str, Any], action: str, why: str) -> None:
        res = self.act([entry])
        self.assertTrue(res.acted, res.reason)
        out = res.outcomes[entry["lane"]]
        self.assertEqual(out.action, action, out.reason)
        self.assertIn(why, out.reason)
        self.assertNotIn("remove", [kind for kind, _ in self.log])
        self.log.clear()

    def test_neg_not_taken_over_does_nothing(self) -> None:
        def boom(_g: str) -> bool:
            raise OSError("record unreadable")
        for check in (lambda g: False, lambda g: 1, lambda g: "yes", boom, "R21",
                      lambda g: g == "R17R18"):
            res = m.act([self.lane()], check, self.probe, self.remove, worktrees=str(self.base))
            self.assertFalse(res.acted)
            self.assertIn("not taken over", res.reason)
            self.assertEqual(res.outcomes, {})
        self.assertEqual(self.log, [])
        self.assertTrue((self.base / "L1").is_dir())

    def test_neg_takeover_lost_between_removals_keeps_the_rest(self) -> None:
        for answer in (False, None, 1, "yes", OSError("record unreadable")):
            with self.subTest(answer=answer):
                self.log.clear()

                def taken(group: str, answer: Any = answer) -> Any:
                    self.assertEqual(group, "R21")
                    if ("remove", "L1 worktree-L1") not in self.log:
                        return True
                    if isinstance(answer, Exception):
                        raise answer
                    return answer
                res = self.act([self.lane("L1"), self.lane("L2"), self.lane("L3")], taken)
                self.assertTrue(res.acted)
                lost = m.Outcome("kept", "takeover lost: group R21 check did not answer True")
                self.assertEqual(res.outcomes["L1"].action, "removed")
                self.assertEqual([res.outcomes[k] for k in ("L2", "L3")], [lost, lost])
                self.assertEqual([what for kind, what in self.log if kind == "remove"], ["L1 worktree-L1"])

    def test_neg_takeover_lost_during_the_probe_keeps_the_worktree(self) -> None:
        self.assertEqual(self.act([self.lane()], lambda g: not self.log).outcomes["L1"].action, "kept")
        self.assertEqual(self.log, [("probe", "L1")])

    def test_neg_folder_swapped_while_the_takeover_is_asked_refused(self) -> None:
        entry, away = self.lane(), self.tmp / "away"

        def taken(_group: str) -> bool:
            if self.log:
                os.rename(self.base / "L1", away)
                _junction(away, self.base / "L1")
            return True
        try:
            res = self.act([entry], taken)
            self.assertEqual(res.outcomes["L1"].action, "refused")
            self.assertIn("link in path", res.outcomes["L1"].reason)
            self.assertEqual(self.log, [("probe", "L1")])
        finally:
            (os.rmdir if os.name == "nt" else os.unlink)(self.base / "L1")

    def test_neg_dirty_worktree_kept(self) -> None:
        self.state["L1"] = {"clean": False}
        self.assertKept(self.lane(), "kept", "not clean")

    def test_neg_unintegrated_branch_kept(self) -> None:
        self.assertKept(self.lane(on_main=[]), "kept", "head not proven")
        self.assertKept(self.lane(on_main="zz"), "kept", "head not proven")
        self.assertKept(self.lane(commits=[C1, H], on_main=[H]), "kept", "not on main: bbbb")
        self.assertKept(self.lane(commits=[C1], on_main=[C1, H]), "kept", "does not end at the head")
        self.assertKept(self.lane(commits=[], on_main=[H]), "kept", "does not end at the head")
        self.assertKept(self.lane(verdict="preserve"), "kept", "plan says preserve")

    def test_neg_state_changed_since_plan_kept(self) -> None:
        self.state["L1"] = {"head": OTHER}
        self.assertKept(self.lane(), "kept", "state changed")
        self.state["L1"] = {"branch": "worktree-other"}
        self.assertKept(self.lane(), "kept", "state changed")

    def test_neg_path_outside_worktrees_refused(self) -> None:
        (self.tmp / "else" / "L1").mkdir(parents=True)
        self.assertKept(self.lane(worktree=str(self.tmp / "else" / "L1")), "refused", "not <worktrees>")
        self.assertKept(self.lane(worktree=str(self.lane("L2")["worktree"])), "refused", "not <worktrees>")
        (self.base / "L3").write_text("x", encoding="utf-8")
        self.assertKept({**self.lane("L1"), "lane": "L3", "worktree": str(self.base / "L3")},
                        "refused", "not a directory")
        self.assertKept({**self.lane("L1"), "lane": "L4", "worktree": str(self.base / "L4")},
                        "refused", "path unreadable")
        for branch in ("main", "refs/heads/ci/x", "-x", "a..b"):
            self.assertKept(self.lane(branch=branch), "refused", "protected or malformed branch")

    def test_neg_lane_id_not_a_plain_name_refused(self) -> None:
        # each of these names another folder than it spells, or is no lane id at all
        for lane in ("..", "...", ".. ", ".", "L1.", "L1 ", " L1", "L1::$INDEX_ALLOCATION", "L1:x",
                     "L1\n", "L\x00x", "", "..\\wts", "a/L1", "LONGNA~1", "-x", "L\u0131", "\u212a1",
                     "L" * 65):
            for verdict in ("remove", "preserve"):
                with self.subTest(lane=lane, verdict=verdict):
                    entry = {**self.lane("L1"), "lane": lane, "verdict": verdict,
                             "worktree": f"{self.base}{os.sep}{lane}"}
                    res = self.act([entry])
                    self.assertEqual(list(res.outcomes), ["#0"])
                    self.assertEqual(res.outcomes["#0"].action, "refused")
                    self.assertIn("lane id not allowed", res.outcomes["#0"].reason)
                    self.assertEqual(self.log, [])

    def test_neg_index_like_lane_never_loses_an_outcome(self) -> None:
        res = self.act([{**self.lane("#1"), "lane": "#1"}, "junk", self.lane("L1")])
        self.assertEqual(list(res.outcomes), ["#0", "#1", "L1"])
        self.assertIn("lane id not allowed", res.outcomes["#0"].reason)
        self.assertIn("malformed entry", res.outcomes["#1"].reason)
        self.assertEqual(res.outcomes["L1"], self.NOT_PLAIN)  # nobody can tell where junk's worktree is
        self.assertEqual(self.log, [])

    def test_neg_entry_changed_by_the_probe_is_not_followed(self) -> None:
        entry = self.lane()

        def probe(_w: str, branch: str) -> Any:
            entry["head"] = OTHER  # never proven on main
            return {"clean": True, "running": False, "branch": branch, "head": OTHER}
        res = m.act([entry], lambda g: g == "R21", probe, self.remove, worktrees=str(self.base))
        self.assertEqual(res.outcomes["L1"].action, "kept")
        self.assertIn("state changed", res.outcomes["L1"].reason)
        self.assertEqual(self.log, [])

    def test_neg_folder_swapped_during_the_probe_refused(self) -> None:
        real = self.tmp / "real"
        real.mkdir()
        for swap, why in ((False, "path unreadable"), (True, "link in path")):
            with self.subTest(why=why):
                entry = self.lane()

                def probe(worktree: str, branch: str, swap: bool = swap) -> Any:
                    os.rmdir(worktree)
                    if swap:
                        _junction(real, Path(worktree))
                    return {"clean": True, "running": False, "branch": branch, "head": H}
                res = m.act([entry], lambda g: g == "R21", probe, self.remove, worktrees=str(self.base))
                self.assertEqual(res.outcomes["L1"].action, "refused")
                self.assertIn(why, res.outcomes["L1"].reason)
                self.assertEqual(self.log, [])

    def test_neg_relative_worktrees_refused(self) -> None:
        self.lane()
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        res = self.act([self.lane(worktree=os.path.join("wts", "L1"))], worktrees="wts")
        self.assertFalse(res.acted)
        self.assertEqual(self.log, [])

    def test_neg_link_refused(self) -> None:
        real = self.tmp / "real"
        real.mkdir()
        _junction(real, self.base / "J1")
        self.assertKept({**self.lane("L1"), "lane": "J1", "worktree": str(self.base / "J1")},
                        "refused", "link in path")
        _junction(self.base, self.tmp / "wlink")
        res = self.act([self.lane(worktree=str(self.tmp / "wlink" / "L1"))],
                       worktrees=str(self.tmp / "wlink"))
        self.assertEqual(res.outcomes["L1"].action, "refused")
        self.assertIn("link in path", res.outcomes["L1"].reason)
        self.assertEqual(self.log, [])
        self.assertTrue(real.is_dir())

    def test_neg_running_lane_kept(self) -> None:
        self.state["L1"] = {"running": True}
        self.assertKept(self.lane(), "kept", "running lane")

    def test_neg_probe_unreadable_kept(self) -> None:
        def boom(_w: str, _b: str) -> Any:
            raise OSError("git hung")
        res = m.act([self.lane()], lambda g: g == "R21", boom, self.remove, worktrees=str(self.base))
        self.assertEqual(res.outcomes["L1"], m.Outcome("kept", "probe raised OSError"))
        for bad in ({"extra": 1}, {"clean": "yes"}, {"running": 0}, {"head": "x"}, {"branch": None},
                    {"branch": _Str("worktree-L1")}):
            self.state["L1"] = bad
            self.assertKept(self.lane(), "kept", "probe unreadable")
        self.assertEqual(self.log, [])

    def test_neg_malformed_input_refused(self) -> None:
        self.assertKept(self.lane(worktree=5), "refused", "malformed entry: lane")
        for plan in ({"L1": self.lane()}, "L1", None):
            self.assertFalse(self.act(plan).acted)
        self.assertFalse(self.act([self.lane()], worktrees=None).acted)
        entry = self.lane()
        del entry["on_main"]
        self.assertKept({**entry, "lane": "L1"}, "refused", "malformed entry")
        self.assertKept(self.lane(head="x"), "refused", "malformed entry")
        self.assertKept(self.lane(branch=None), "refused", "malformed entry")
        self.assertEqual(self.log, [])

    def test_neg_entry_shape_is_exact(self) -> None:
        self.assertKept(self.lane(extra=1), "refused", "malformed entry: not a mapping")
        for field in ("lane", "verdict", "worktree", "branch", "head"):
            with self.subTest(field=field):
                entry = self.lane()
                entry[field] = _Str(entry[field])
                res = self.act([entry])
                self.assertEqual(res.outcomes, {"#0" if field == "lane" else "L1": m.Outcome(
                    "refused", "malformed entry: lane, verdict, worktree, branch, head types")})
        self.assertEqual(self.log, [])

    def test_neg_only_the_exact_remove_verdict_acts(self) -> None:
        for verdict in ("unknown", "", "Remove", "remove "):
            with self.subTest(verdict=verdict):
                self.assertKept(self.lane(verdict=verdict), "kept", f"plan says {verdict}")

    def test_neg_proof_covers_the_tip_and_every_commit(self) -> None:
        for commits, on_main, why in (
                ([H, C1], [H, C1], "does not end at the head"),
                ([C1, OTHER, H], [C1, H], "not on main: cccc"),
                ({H: 1}, [H], "does not end at the head"),
                (["zz", H], ["zz", H], "does not end at the head"),
                ([H], {H: 1}, "not on main: aaaa"),
                (None, {H: 1}, "head not proven"),
                (None, [H, "zz"], "head not proven")):
            with self.subTest(commits=commits, on_main=on_main):
                self.assertKept(self.lane(commits=commits, on_main=on_main), "kept", why)

    def test_neg_callbacks_of_the_wrong_kind_keep_the_worktree(self) -> None:
        def pairs(_w: str, branch: str) -> Any:
            return [("clean", True), ("running", False), ("branch", branch), ("head", H)]
        self.stays = {"L1"}
        for probe, remove, why in ((None, self.remove, "probe raised TypeError"),
                                   (pairs, self.remove, "probe unreadable: not a mapping"),
                                   (self.probe, None, "folder still there: remove raised TypeError")):
            with self.subTest(why=why):
                res = m.act([self.lane()], lambda g: g == "R21", probe, remove,  # type: ignore[arg-type]
                            worktrees=str(self.base))
                self.assertEqual(res.outcomes["L1"].action, "kept")
                self.assertIn(why, res.outcomes["L1"].reason)
        self.assertEqual(self.log, [("probe", "L1")] * 2)

    def test_neg_input_that_raises_is_a_refusal(self) -> None:
        res = self.act(_RaisingList([self.lane()]))
        self.assertEqual(res, m.Result(False, "input raised ValueError", {}))
        self.assertEqual(self.log, [])

    def test_neg_worktrees_folder_by_the_planner_root_rule(self) -> None:
        base = str(self.base)
        forms: list[Any] = [self.base, f"{self.tmp}{os.sep}x{os.sep}..{os.sep}wts", f"{base}{os.sep}.",
                            f" {base}", f"{base} ", "", f"{base}\u0131"]
        if os.name == "nt":
            forms += ["\\\\?\\" + base, "\\\\.\\" + base, "\\\\localhost\\" + base.replace(":", "$"),
                      base[2:], base[:2] + "wts"]
        for root in forms:
            with self.subTest(root=root):
                res = self.act([self.lane(worktree=f"{root}{os.sep}L1")], worktrees=root)
                self.assertEqual(res, m.Result(False, "worktrees is not an absolute folder", {}))
        self.assertEqual(self.log, [])

    def test_neg_worktree_spelled_another_way_refused(self) -> None:
        # "l1" is another folder where per-directory case sensitivity is on
        for spelled in ("l1", f".{os.sep}L1", f"x{os.sep}..{os.sep}L1", "L1 ", f"L1{os.sep}L1"):
            with self.subTest(spelled=spelled):
                self.assertKept(self.lane(worktree=f"{self.base}{os.sep}{spelled}"), "refused",
                                "not <worktrees>/L1")

    def test_neg_deleted_folder_is_never_recorded_as_kept(self) -> None:
        for answer, branch, said in (
                (True, "deleted", "returned True"), (False, "kept", "returned False"),
                (None, "unclear", "returned NoneType"), (1, "unclear", "returned int"),
                (10 ** 5000, "unclear", "returned int"), ([True], "unclear", "returned list"),
                (OSError("branch -d refused"), "unclear", "raised OSError")):
            with self.subTest(branch=branch, said=said):
                self.failing = {"L1": answer}
                res = self.act([self.lane("L1"), self.lane("L2")])
                self.assertFalse((self.base / "L1").exists())
                self.assertEqual(res.outcomes["L1"], m.Outcome(
                    "removed", f"folder gone, branch {branch}: remove {said}"))
                self.assertEqual(res.outcomes["L2"].action, "removed")

    def test_neg_folder_still_there_is_kept_whatever_remove_answers(self) -> None:
        self.stays = {"L1"}
        for answer, said in ((True, "returned True"), (False, "returned False"), (0, "returned int"),
                             ("error", "returned str"), (OSError("locked"), "raised OSError")):
            with self.subTest(said=said):
                self.failing = {"L1": answer}
                res = self.act([self.lane("L1"), self.lane("L2")])
                self.assertTrue((self.base / "L1").is_dir())
                self.assertEqual(res.outcomes["L1"], m.Outcome("kept", f"folder still there: remove {said}"))
                self.assertEqual(res.outcomes["L2"].action, "removed")

    def test_neg_unreadable_folder_after_a_remove_is_unclear(self) -> None:
        real = os.lstat
        for error in (PermissionError, NotADirectoryError, OSError, RuntimeError):
            def lstat(path: Any, error: type[Exception] = error) -> os.stat_result:
                if Path(path).name == "L1" and ("remove", "L1 worktree-L1") in self.log:
                    raise error("no answer")
                return real(path)
            for answer in (True, False, OSError("locked")):
                with self.subTest(error=error.__name__, answer=answer):
                    self.log.clear()
                    self.failing = {"L1": answer}
                    plan = [self.lane("L1"), self.lane("L2")]
                    with mock.patch.object(os, "lstat", lstat):
                        res = self.act(plan)
                    self.assertEqual(res.outcomes["L1"].action, "unclear")
                    said = "raised OSError" if isinstance(answer, Exception) else f"returned {answer}"
                    self.assertEqual(res.outcomes["L1"].reason, (
                        f"folder unreadable ({error.__name__}): remove {said}" if issubclass(error, OSError)
                        else f"check raised {error.__name__}"))
                    # L1's path cannot be walked now, so it may lead into L2
                    self.assertEqual(res.outcomes["L2"], m.Outcome(
                        "refused", f"another entry's worktree path cannot be followed: {error.__name__}")
                        if issubclass(error, OSError) else m.Outcome("unclear", "check raised RuntimeError"))
                    self.assertEqual([what for kind, what in self.log if kind == "remove"], ["L1 worktree-L1"])

    def test_neg_raising_entry_keeps_the_record_of_the_others(self) -> None:
        res = self.act([self.lane("L1"), _Raising(), self.lane("L2")])
        self.assertTrue(res.acted)
        self.assertEqual(res.outcomes["#1"], m.Outcome("kept", "check raised ValueError"))
        self.assertEqual([res.outcomes[k] for k in ("L1", "L2")], [self.NOT_PLAIN] * 2)
        self.assertEqual(self.log, [])

    def test_planned_lane_removed(self) -> None:
        plan = [self.lane("L1"), self.lane("L2", commits=[C1, H], on_main=[C1, H]),
                self.lane("L3", verdict="preserve")]
        res = self.act(plan)
        self.assertTrue(res.acted)
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed", "removed", "kept"])
        # one at a time: each entry is probed twice just before its own removal, with the plan's branch
        self.assertEqual(self.log, [("probe", "L1"), ("probe", "L1"), ("remove", "L1 worktree-L1"),
                                    ("probe", "L2"), ("probe", "L2"), ("remove", "L2 worktree-L2")])

        self.assertEqual([p.name for p in self.base.iterdir()], ["L3"])

    def test_neg_target_named_twice_refuses_the_whole_plan(self) -> None:
        one = self.lane("L1")
        for kind, other in (
                ("lane", self.lane("L1", verdict="preserve")),
                ("lane", {**one, "lane": "l1", "worktree": str(self.base / "l1"), "branch": "x"}),
                ("lane", {"lane": "L1"}),
                ("lane", {**self.lane("L2"), "lane": _Str("L1")}),
                ("worktree", self.lane("L2", verdict="preserve", worktree=one["worktree"])),
                ("worktree", {"worktree": one["worktree"].upper() + os.sep}),
                ("branch", self.lane("L2", branch="refs/heads/worktree-L1")),
                ("branch", self.lane("L2", verdict="unknown", branch="WORKTREE-l1"))):
            for plan in ([one, other], [other, one], [self.lane("L3"), other, one]):
                with self.subTest(kind=kind, plan=plan):
                    res = self.act(plan)
                    self.assertFalse(res.acted)
                    self.assertIn(f"{kind} named by two entries", res.reason)
                    self.assertEqual((res.outcomes, self.log), ({}, []))

    def test_neg_empty_names_are_not_one_target(self) -> None:
        res = self.act([self.lane("L1"), self.lane("L2", branch=""), self.lane("L3", branch="")])
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed", "refused", "refused"])

    def test_neg_folder_that_holds_another_entrys_worktree_refused(self) -> None:
        # git status hides an ignored inner worktree and git worktree remove deletes both
        inner = os.path.join(str(self.base), "L1", ".claude", "worktrees", "N1")
        os.makedirs(inner)
        for worktree in (inner, inner.upper(), inner.replace("\\", "/")):
            for over in ({}, {"verdict": "preserve"}, {"verdict": "unknown"}, {"head": None}):
                nested = {**self.lane("L1"), "lane": "N1", "branch": "worktree-N1",
                          "worktree": worktree, **over}
                for turn in (1, -1):
                    with self.subTest(worktree=worktree, over=over, turn=turn):
                        self.log.clear()
                        res = self.act([self.lane("L1"), self.lane("L10"), nested][::turn])
                        self.assertEqual(res.outcomes["L1"], m.Outcome(
                            "refused", "another entry's worktree is inside it"))
                        self.assertEqual(res.outcomes["L10"].action, "removed")
                        self.assertEqual(self.log, [("probe", "L10")] * 2 + [("remove", "L10 worktree-L10")])

    def test_outside_folder_named_like_a_lane_is_no_holder(self) -> None:
        for made in (True, False):  # the same name elsewhere, on the disk or gone by git's own word
            outside = self.tmp / f"other{made}" / "L1" / "N1"
            if made:
                outside.mkdir(parents=True)
            entry = {**self.lane("L2"), "lane": "N1", "branch": "worktree-N1", "worktree": str(outside),
                     "prunable": not made}
            for turn in (1, -1):
                with self.subTest(made=made, turn=turn):
                    res = self.act([self.lane("L1"), entry][::turn])
                    self.assertEqual(res.outcomes["L1"].action, "removed", res.outcomes)
                    self.assertEqual(res.outcomes["N1"].action, "refused")

    HELD = m.Outcome("refused", "another entry's worktree is inside it")
    NOT_PLAIN = m.Outcome("refused", "another entry's worktree is not a plain absolute path")
    LOST = m.Outcome("refused", "another entry's worktree path cannot be followed")
    GONE = m.Outcome("refused", LOST.reason + ": a folder on it is not there")
    ALIAS = m.Outcome("refused", LOST.reason + ": its drive is an alias")

    def link(self, target: Path, name: str) -> Path:
        """A junction at ``name`` (under the temp folder), removed before the temp folder is."""
        link = self.tmp / name
        link.parent.mkdir(parents=True, exist_ok=True)
        _junction(target, link)
        self.addCleanup(lambda: (os.rmdir if os.name == "nt" else os.unlink)(link))
        return link

    def inner(self, worktree: object) -> dict[str, Any]:
        """An entry for the worktree of N1, spelled as ``worktree``."""
        return {**self.lane("L2"), "lane": "N1", "branch": "worktree-N1",
                "worktree": str(worktree) if isinstance(worktree, Path) else worktree}

    def test_neg_inner_worktree_by_an_alias_path_refused(self) -> None:
        entry = self.lane("L1")
        (self.base / "L1" / "sub" / "N1").mkdir(parents=True)
        lane = self.base / "L1"
        for what, worktree in (
                ("the worktrees folder", self.link(self.base, "a1") / "L1" / "N1"),
                ("the lane", self.link(lane, "a2") / "N1"),
                ("the lane, inner one gone", self.link(lane, "a3") / "gone" / "N1"),
                ("a folder deeper inside", self.link(lane / "sub", "a4") / "N1"),
                ("the same, named like the lane", self.link(lane / "sub", "o5/L1") / "N1"),
                ("the inner worktree", self.link(lane / "sub" / "N1", "a6/N1")),
                ("the lane, as another entry's own", self.link(lane, "a7/N1"))):
            for turn in (1, -1):
                with self.subTest(link_to=what, turn=turn):
                    res = self.act([entry, self.inner(worktree)][::turn])
                    self.assertEqual(res.outcomes["L1"], self.HELD)
                    self.assertEqual(self.log, [])

    def test_neg_worktree_spelled_inside_but_led_outside_refused(self) -> None:
        entry, away = self.lane("L1"), self.tmp / "away"
        (away / "N1").mkdir(parents=True)
        worktree = self.link(away, str(self.base / "L1" / "out")) / "N1"
        for spelled in (str(worktree), str(worktree).upper()):
            with self.subTest(spelled=spelled):
                self.assertEqual(self.act([entry, self.inner(spelled)]).outcomes["L1"], self.HELD)
        self.assertEqual(self.log, [])

    def test_neg_alias_made_during_the_run_refused(self) -> None:
        # a folder at the outside path when the run starts; a callback of the run makes it lead into L1
        for when in ("remove", "probe"):
            with self.subTest(when=when):
                self.log.clear()
                plan = [self.lane("L2"), self.lane("L1"), self.inner(self.tmp / when / "x" / "N1")]
                (self.base / "L1" / "N1").mkdir(exist_ok=True)
                (self.tmp / when / "x" / "N1").mkdir(parents=True)

                def make(at: str, name: str, when: str = when) -> None:
                    if (at, name) == (when, "L2" if when == "remove" else "L1"):
                        (self.tmp / when / "x" / "N1").rmdir()
                        (self.tmp / when / "x").rmdir()
                        self.link(self.base / "L1", f"{when}/x")

                def probe(worktree: str, branch: str) -> Any:
                    make("probe", Path(worktree).name)
                    return self.probe(worktree, branch)

                def remove(worktree: str, branch: str) -> Any:
                    make("remove", Path(worktree).name)
                    return self.remove(worktree, branch)
                res = m.act(plan, lambda g: True, probe, remove, worktrees=str(self.base))
                self.assertEqual(res.outcomes["L2"].action, "removed")
                self.assertEqual(res.outcomes["L1"], self.HELD)
                self.assertNotIn(("remove", "L1 worktree-L1"), self.log)

    def test_neg_lane_folder_made_again_during_the_run_refused(self) -> None:
        plan = [self.lane("L2"), self.lane("L1"), self.inner(self.link(self.base, "alias") / "L1" / "N1")]
        (self.base / "L1" / "N1").mkdir()

        def remove(worktree: str, branch: str) -> Any:
            os.rmdir(self.base / "L1" / "N1")
            os.rmdir(self.base / "L1")
            (self.base / "L1" / "N1").mkdir(parents=True)
            return self.remove(worktree, branch)
        res = m.act(plan, lambda g: True, self.probe, remove, worktrees=str(self.base))
        self.assertEqual(res.outcomes["L2"].action, "removed")
        self.assertEqual(res.outcomes["L1"], self.HELD)

    def test_neg_worktree_value_that_is_not_one_plain_path_refused(self) -> None:
        (self.base / "L1" / "N1").mkdir(parents=True)
        base, seen, real = str(self.base), list[str](), os.lstat
        inner = os.path.join(base, "L1", "N1")
        dotted = os.path.join(base, "x", "..", "L1", "N1")

        def spy(path: Any) -> os.stat_result:
            seen.append(str(path))
            return real(path)

        class Same(str):  # says that it is the lane's own entry
            __hash__ = str.__hash__

            def __eq__(self, _other: object) -> bool:
                return True
        for worktree in (
                dotted, dotted.replace("\\", "/"), "\\\\localhost\\C$" + inner[2:], "//localhost/C$" + inner[2:],
                "\\\\?\\" + inner, "\\\\.\\" + inner, os.path.join(base, ".", "L1", "N1"), inner.encode(), 7, 0, True,
                None, [inner], {"path": inner}, Same(inner), os.path.join(base, "L1.", "N1"),
                os.path.join(base, "L1 ", "N1"), os.path.join(base, "L1::$INDEX_ALLOCATION", "N1"),
                inner + "\0", inner + " ", " " + inner, os.path.join(base, "L\uff11", "N1"), base[:2],
                r"\\host\share\L1\N1", os.path.join("L1", "N1"), "\\L1\\N1", "~\\N1"):
            for turn in (1, -1):
                with self.subTest(worktree=str(worktree)[-60:], turn=turn), mock.patch.object(os, "lstat", spy):
                    seen.clear()
                    res = self.act([self.lane("L1"), self.inner(worktree)][::turn])
                    self.assertEqual(res.outcomes["L1"], self.NOT_PLAIN)
                    self.assertEqual([at for at in seen if len(at) > len(base) + 3], [])  # never looked up
        with self.subTest("Path"):
            res = self.act([self.lane("L1"), {**self.inner(""), "worktree": Path(inner)}])
            self.assertEqual(res.outcomes["L1"], self.NOT_PLAIN)
        with self.subTest("no worktree key"):
            entry = self.inner(inner)
            del entry["worktree"]
            self.assertEqual(self.act([self.lane("L1"), entry]).outcomes["L1"], self.NOT_PLAIN)
        self.assertEqual(self.log, [])

    def git(self, repo: Path, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("GIT_")}
        env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}  # no signing, no hooks of this PC
        return subprocess.run(
            ("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "core.hooksPath=",
             "-c", "commit.gpgsign=false", *args),
            cwd=repo, env=env, check=True, capture_output=True, text=True, encoding="utf-8").stdout

    def test_paths_as_git_prints_them_are_understood(self) -> None:
        """``git worktree list --porcelain`` of a real repository: main, two lanes, one inside another folder."""
        repo = Path(os.path.realpath(self.tmp)) / "repo"
        base = repo / ".claude" / "worktrees"

        def git(*args: str) -> str:
            return self.git(repo, *args)
        repo.mkdir()
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "c")
        for lane in ("L1", "L2"):
            git("worktree", "add", "-q", "-b", f"worktree-{lane}", str(base / lane))
        git("worktree", "add", "-q", "--detach", str(self.tmp / "review" / "R1"))
        found = [line.removeprefix("worktree ") for line in git("worktree", "list", "--porcelain").splitlines()
                 if line.startswith("worktree ")]
        self.assertEqual([Path(at).name for at in found], ["repo", "L1", "L2", "R1"])

        def plan(paths: list[str]) -> list[dict[str, Any]]:
            return [self.lane(Path(at).name, worktree=at, verdict="remove" if Path(at).name == "L1" else "keep")
                    for at in paths]
        self.stays.add("L1")  # git's own files are in it; the answer of the real remove is not under test
        res = self.act(plan(found), worktrees=str(base))
        self.assertIn(("remove", "L1 worktree-L1"), self.log, res.outcomes)
        self.log.clear()
        git("worktree", "add", "-q", "--detach", str(base / "L1" / "N1"))
        inner = [at for at in git("worktree", "list", "--porcelain").splitlines() if at.endswith("/N1")]
        res = self.act(plan([*found, inner[0].removeprefix("worktree ")]), worktrees=str(base))
        self.assertEqual((res.outcomes["L1"], self.log), (self.HELD, []))

    def test_neg_chain_of_junctions_through_the_lane_refused(self) -> None:
        entry, away = self.lane("L1"), self.tmp / "away"
        (away / "N1").mkdir(parents=True)
        out = self.link(away, str(self.base / "L1" / "out"))
        via = self.link(out, "via")  # its own text names the link inside the lane, its end is outside
        for what, worktree in (("chain", via / "N1"), ("chain end", via), ("longer", self.link(via, "v2") / "N1"),
                               ("gone below", via / "gone" / "N1")):
            for turn in (1, -1):
                with self.subTest(what=what, turn=turn):
                    res = self.act([entry, self.inner(worktree)][::turn])
                    self.assertEqual(res.outcomes["L1"], self.HELD)
        self.assertEqual(self.log, [])

    def test_link_outside_the_lane_is_no_holder(self) -> None:
        (self.tmp / "away" / "N1").mkdir(parents=True)
        worktree = self.link(self.link(self.tmp / "away", "b1"), "b2") / "N1"
        res = self.act([self.lane("L1"), self.inner(worktree)])
        self.assertEqual(res.outcomes["L1"].action, "removed", res.outcomes)

    def test_neg_link_that_cannot_be_followed_refused(self) -> None:
        lane, link = self.lane("L1"), self.link(self.tmp, "ln")
        for target, reason in ((r"\\host\share", ""), ("\\\\?\\UNC\\host\\share", ""), ("away", ""), (r"..\wts", ""),
                               ("\\\\?\\Volume{0}\\", ""), ("", ""), (str(link), ""),
                               (PermissionError("no"), ": PermissionError"), (ValueError("no"), ": ValueError")):
            with self.subTest(target=str(target)[-30:]), mock.patch.object(
                    os, "readlink", side_effect=target if isinstance(target, Exception) else lambda _at, t=target: t):
                res = self.act([lane, self.inner(link / "N1")])
                self.assertEqual(res.outcomes["L1"], m.Outcome("refused", self.LOST.reason + reason))
        self.assertEqual(self.log, [])

    def test_neg_drive_that_is_an_alias_refused(self) -> None:
        # subst and mapped drives, wherever they lead: a folder, one inside the lane, a share, another drive
        real = os.path.realpath
        (self.tmp / "away").mkdir()
        gone = m.Outcome("refused", self.LOST.reason + ": FileNotFoundError")
        for drive, want in ((str(self.base), self.ALIAS), (str(self.base / "L1"), self.ALIAS),
                            (r"\\host\share", self.ALIAS), ("R:\\", self.ALIAS),
                            (str(self.tmp / "away"), self.ALIAS), (FileNotFoundError("no"), gone)):
            def resolve(path: Any, drive: Any = drive, **kw: Any) -> str:
                if str(path).upper() != "Q:\\":
                    return real(path, **kw)
                if isinstance(drive, Exception):
                    raise drive
                return drive

            def lstat(path: Any, real_lstat: Any = os.lstat) -> os.stat_result:
                self.assertNotIn(str(path)[:1].upper(), ("Q", "R"))
                return real_lstat(path)
            with self.subTest(drive=str(drive)[-30:]), mock.patch.object(os.path, "realpath", resolve), \
                    mock.patch.object(os, "lstat", lstat):
                self.log.clear()
                for prunable in (False, True):
                    entry = {**self.inner("Q:\\L1\\N1"), "prunable": prunable}
                    self.assertEqual(self.act([self.lane("L1"), entry]).outcomes["L1"], want)
                self.assertEqual(self.log, [])

    def test_neg_link_to_an_aliased_drive_refused(self) -> None:
        real, link = os.path.realpath, self.link(self.tmp, "ln")
        with mock.patch.object(os, "readlink", lambda _at: "Q:\\x"), mock.patch.object(
                os.path, "realpath", lambda path, **kw: r"C:\y" if str(path) == "Q:\\" else real(path, **kw)):
            self.assertEqual(self.act([self.lane("L1"), self.inner(link)]).outcomes["L1"], self.ALIAS)
        self.assertEqual(self.log, [])

    def test_neg_final_folder_inside_the_lane_refused(self) -> None:
        """The walk sees nothing; only the folder that opening the path leads to is in the lane."""
        lane, out, real = self.lane("L1"), self.tmp / "o" / "N1", os.path.realpath
        inner = self.base / "L1" / "sub" / "N1"
        for made in (inner, out, self.tmp / "third"):
            made.mkdir(parents=True)
        for final, opened, want in ((inner, inner, self.HELD), (self.base / "L1", self.base / "L1", self.HELD),
                                    (inner, out, self.LOST), (self.tmp / "third", out, self.LOST)):
            def resolve(path: Any, final: Path = final, **kw: Any) -> str:
                return real(final if str(path) == str(out) else path, **kw)

            def stat(path: Any, opened: Path = opened, real_stat: Any = os.stat, **kw: Any) -> os.stat_result:
                return real_stat(opened if str(path) == str(out) else path, **kw)
            with self.subTest(final=final.name, opened=opened.name), \
                    mock.patch.object(os.path, "realpath", resolve), mock.patch.object(os, "stat", stat):
                self.assertEqual(self.act([lane, self.inner(out)]).outcomes["L1"], want)
        for error in (FileNotFoundError, PermissionError, OSError):
            with self.subTest(error=error.__name__), mock.patch.object(os.path, "realpath", side_effect=lambda path, **kw: (
                    real(path, **kw) if str(path) != str(out) else (_ for _ in ()).throw(error("no")))):
                self.assertEqual(self.act([lane, self.inner(out)]).outcomes["L1"],
                                 m.Outcome("refused", f"{self.LOST.reason}: {error.__name__}"))
        self.assertEqual(self.log, [])

    def test_neg_missing_folder_of_another_entry_refused(self) -> None:
        away = self.tmp / "away"
        away.mkdir()
        dangling = self.link(away, "dangling")
        chain = self.link(dangling, "chain")
        away.rmdir()
        lane, plain = self.lane("L1"), self.tmp / "nothing" / "N1"
        for what, worktree, prunable, want in (
                ("plain", plain, None, self.GONE), ("plain, not prunable", plain, False, self.GONE),
                ("plain, prunable", plain, True, None),
                ("not a bool", plain, "yes", self.GONE), ("not a bool", plain, 1, self.GONE),
                ("link", dangling, None, self.GONE), ("link, prunable", dangling, True, self.GONE),
                ("below a link", dangling / "N1", True, self.GONE), ("chain", chain / "N1", True, self.GONE)):
            for turn in (1, -1):
                with self.subTest(what=what, turn=turn, prunable=prunable):
                    self.log.clear()
                    (self.base / "L1").mkdir(exist_ok=True)
                    entry = self.inner(worktree) | ({} if prunable is None else {"prunable": prunable})
                    res = self.act([lane, entry][::turn])
                    if want is None:
                        self.assertEqual(res.outcomes["L1"].action, "removed", res.outcomes)
                        continue
                    self.assertEqual((res.outcomes["L1"], self.log), (want, []))
                    if prunable is not None and type(prunable) is not bool:
                        self.assertIn("malformed entry", res.outcomes["N1"].reason)

    def test_neg_only_a_removed_folder_is_no_longer_asked_for(self) -> None:
        plan = [self.lane("L1"), self.lane("L2"), self.lane("L3")]
        res = self.act(plan)
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed"] * 3)
        plan = [self.lane("L1"), self.lane("L2"), self.lane("L3")]

        def probe(worktree: str, branch: str) -> Any:  # somebody else deletes L3 while L1 is looked at
            if Path(worktree).name == "L1" and (self.base / "L3").exists():
                (self.base / "L3").rmdir()
            return self.probe(worktree, branch)
        self.log.clear()
        res = m.act(plan, lambda _g: True, probe, self.remove, worktrees=str(self.base))
        self.assertEqual([res.outcomes[k] for k in ("L1", "L2")], [self.GONE] * 2)
        self.assertEqual([what for kind, what in self.log if kind == "remove"], [])

    def test_neg_part_of_another_entrys_path_that_cannot_be_read_refused(self) -> None:
        real, part = os.lstat, self.tmp / "o"
        (part / "x").mkdir(parents=True)
        no_number = os.stat_result((16895, 0, 0, 1, 0, 0, 0, 0, 0, 0))
        for answer, reason in ((PermissionError("no"), ": PermissionError"), (OSError("no"), ": OSError"),
                               (ValueError("no"), ": ValueError"), (NotADirectoryError("no"), ": NotADirectoryError"),
                               (no_number, "")):
            def lstat(path: Any, answer: Any = answer) -> os.stat_result:
                if Path(path) != part:
                    return real(path)
                if isinstance(answer, Exception):
                    raise answer
                return answer
            with self.subTest(answer=repr(answer)[:30]), mock.patch.object(os, "lstat", lstat):
                res = self.act([self.lane("L1"), self.inner(part / "x" / "N1")])
                self.assertEqual(res.outcomes["L1"], m.Outcome("refused", self.LOST.reason + reason))
        self.assertEqual(self.log, [])

    def test_neg_missing_part_beyond_the_old_path_limit_refused(self) -> None:
        real, deep = os.lstat, str(self.tmp / "o")
        os.mkdir(deep)
        while len(deep) < 300:
            deep = os.path.join(deep, "d" * 40)

        def lstat(path: Any) -> os.stat_result:  # as without long path support: there, but "not found"
            if len(str(path)) >= 260:
                raise FileNotFoundError("too long")
            return real(self.tmp / "o" if str(path).startswith(str(self.tmp / "o")) else path)
        with mock.patch.object(os, "lstat", lstat):
            res = self.act([self.lane("L1"), self.inner(deep)])
            self.assertEqual(res.outcomes["L1"], self.GONE)
            res = self.act([self.lane("L1"), {**self.inner(deep), "prunable": True}])  # git may not see it either
        self.assertEqual(res.outcomes["L1"], self.GONE)
        self.assertEqual(self.log, [])

    def test_neg_30000_character_path_keeps_memory_small(self) -> None:
        long = str(self.tmp) + os.sep + os.sep.join("a" * 15_000)
        lane = self.lane("L1")
        for what, plan, base in (("missing", [lane, self.inner(long)], str(self.base)),
                                 ("there", [lane, self.inner(long)], str(self.base)),
                                 ("worktrees", [{**lane, "worktree": os.path.join(long, "L1")}], long)):
            real = os.lstat

            def lstat(path: Any, what: str = what) -> os.stat_result:
                inside = what != "missing" and str(path).startswith(str(self.tmp) + os.sep + "a")
                return real(self.tmp if inside else path)
            with self.subTest(what=what), mock.patch.object(os, "lstat", lstat):
                tracemalloc.start()
                try:
                    m.act(plan, lambda _g: True, self.probe, self.remove, worktrees=base)
                    peak = tracemalloc.get_traced_memory()[1]
                finally:
                    tracemalloc.stop()
                self.assertLess(peak, 50 * 2**20)

    def test_neg_lane_folder_without_a_file_number_refused(self) -> None:
        entry, real = self.lane("L1"), os.lstat

        def lstat(path: Any) -> os.stat_result:
            st = real(path)
            return os.stat_result((st.st_mode, 0, *st[2:]), {"st_file_attributes": 16}) if str(path) == entry["worktree"] else st
        with mock.patch.object(os, "lstat", lstat):
            self.assertKept(entry, "refused", "path unreadable: no file number")

    def test_resolver_crash_keeps_the_record_of_earlier_removals(self) -> None:
        plan, real = [self.lane("L2"), self.lane("L1"), self.lane("L3")], os.path.realpath

        def crashing(path: Any, **kw: Any) -> str:
            if ("remove", "L2 worktree-L2") in self.log:
                raise RuntimeError("odd")
            return real(path, **kw)
        with mock.patch.object(os.path, "realpath", crashing):
            res = self.act(plan)
        self.assertTrue(res.acted)
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed", "unclear", "unclear"])
        self.assertEqual([what for kind, what in self.log if kind == "remove"], ["L2 worktree-L2"])

    def test_ancestor_name_is_no_holder(self) -> None:
        self.base = self.tmp / "L1" / "wts"
        self.base.mkdir(parents=True)
        nested = {**self.lane("L1"), "lane": "N1", "branch": "worktree-N1",
                  "worktree": os.path.join(str(self.base), "L1", "N1")}
        res = self.act([self.lane("L1"), nested])  # really inside: still refused
        self.assertEqual(res.outcomes["L1"], m.Outcome("refused", "another entry's worktree is inside it"))
        self.assertEqual(self.log, [])
        res = self.act([self.lane("L1"), self.lane("L2")])
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed", "removed"], res.outcomes)

    def look(self, turn: int, change: Any) -> tuple[Any, Any]:
        """A probe that calls ``change`` during look number ``turn``, and a takeover check for turn 0."""
        def probe(worktree: str, branch: str) -> Any:
            found = self.probe(worktree, branch)
            if self.log.count(("probe", "L1")) == turn:
                change()
                found = self.probe(worktree, branch) if turn == 2 else found
            return found

        def taken(_group: str) -> bool:
            if turn == 0 and self.log.count(("probe", "L1")) == 1:
                change()
            return True
        return probe, taken

    def test_neg_other_entry_path_not_absolute_refused(self) -> None:
        # none of these names the lane's folder, so nothing else refuses them
        for worktree in (os.path.join("x", "N1"), "\\x\\N1", "C:N1", ""):
            for turn in (1, -1):
                with self.subTest(worktree=worktree, turn=turn):
                    res = self.act([self.lane("L1"), self.inner(worktree)][::turn])
                    self.assertEqual(res.outcomes["L1"], self.NOT_PLAIN)
                    self.assertEqual(self.log, [])

    def test_neg_junction_in_the_middle_of_another_entrys_path_refused(self) -> None:
        # via/out/N1: "via" leads into the lane, "out" leads out of it again, so the end is outside
        entry, away = self.lane("L1"), self.tmp / "away"
        (away / "N1").mkdir(parents=True)
        self.link(away, str(self.base / "L1" / "out"))
        worktree = self.link(self.base / "L1", "via") / "out" / "N1"
        self.assertTrue(worktree.is_dir())
        for spelled in (str(worktree), str(worktree).upper()):
            with self.subTest(spelled=spelled):
                self.assertEqual(self.act([entry, self.inner(spelled)]).outcomes["L1"], self.HELD)
        self.assertEqual(self.log, [])

    def test_neg_state_changed_during_the_last_takeover_question_refused(self) -> None:
        """Whichever question changes the state, no removal follows it; a question never asked changes nothing."""
        for change in ({"head": OTHER}, {"clean": False}, {"running": True}, {"branch": "other"}, {"head": None}):
            for turn in (2, 3):  # question 1 comes before any probe; 3 would follow the last look
                with self.subTest(change=str(change), turn=turn):
                    self.log.clear()
                    self.state.clear()
                    asked: list[int] = []

                    def taken(_group: str, change: Any = change, asked: list[int] = asked, turn: int = turn) -> bool:
                        asked.append(len(self.log))
                        if len(asked) == turn:
                            self.state["L1"] = {"clean": True, "running": False, "branch": "worktree-L1",
                                                "head": H, **change}
                        return True
                    res = m.act([self.lane("L1")], taken, self.probe, self.remove, worktrees=str(self.base))
                    self.assertEqual("removed" == res.outcomes["L1"].action, not self.state, res.outcomes)
                    self.assertEqual(("remove", "L1 worktree-L1") in self.log, not self.state)
                    self.assertEqual(asked, [0, 1])  # never after the last look
                    if not self.state:
                        (self.base / "L1").mkdir(exist_ok=True)

    def test_missing_parent_of_a_prunable_entry_is_no_doubt(self) -> None:
        entry = self.inner(self.tmp / "gone" / "L1" / "N1")
        self.assertEqual(self.act([self.lane("L1"), entry]).outcomes["L1"], self.GONE)
        res = self.act([self.lane("L1"), {**entry, "prunable": True}])
        self.assertEqual(res.outcomes["L1"].action, "removed", res.outcomes)

    def test_neg_folder_replaced_between_the_probe_and_the_removal_refused(self) -> None:
        for turn in (1, 2, 0):  # during the first look, the second look, the last takeover question
            with self.subTest(turn=turn):
                self.log.clear()

                def swap(turn: int = turn) -> None:
                    if not (self.base / f"old{turn}").exists():
                        (self.base / "L1").rename(self.base / f"old{turn}")
                        (self.base / "L1").mkdir()
                probe, taken = self.look(turn, swap)
                res = m.act([self.lane("L1")], taken, probe, self.remove, worktrees=str(self.base))
                self.assertTrue((self.base / f"old{turn}").is_dir())
                self.assertEqual(res.outcomes["L1"], m.Outcome(
                    "refused", "another folder is there now than before the probe"))
                self.assertNotIn("remove", [kind for kind, _ in self.log])

    def test_neg_state_changed_between_the_probe_and_the_removal_refused(self) -> None:
        for change in ({"head": C1}, {"branch": "worktree-L2"}, {"clean": False}, {"running": True},
                       {"head": None}):
            with self.subTest(change=change):
                self.log.clear()
                self.state.clear()
                probe, taken = self.look(2, lambda change=change: self.state.update(L1=change))
                res = m.act([self.lane("L1")], taken, probe, self.remove, worktrees=str(self.base))
                self.assertEqual(res.outcomes["L1"], m.Outcome(
                    "refused", "changed between the probe and the removal"))
                self.assertNotIn("remove", [kind for kind, _ in self.log])

    def test_neg_second_probe_that_raises_refused(self) -> None:
        def boom() -> None:
            raise OSError("git gone")
        probe, taken = self.look(2, boom)
        res = m.act([self.lane("L1")], taken, probe, self.remove, worktrees=str(self.base))
        self.assertEqual(res.outcomes["L1"].action, "refused", res.outcomes)
        self.assertEqual(self.log, [("probe", "L1")] * 2)

    def test_neg_folder_identity_unreadable_refused(self) -> None:
        entry, real = self.lane("L1"), os.lstat

        def lstat(path: Any, **kw: Any) -> os.stat_result:
            if str(path) == entry["worktree"]:
                raise PermissionError("no")
            return real(path, **kw)
        with mock.patch.object(m, "_linked", lambda path: None), mock.patch.object(m.os, "lstat", lstat):
            res = self.act([entry])
        self.assertEqual(res.outcomes["L1"], m.Outcome("refused", "path unreadable: PermissionError"))
        self.assertEqual(self.log, [])

    def test_neg_nul_in_the_worktrees_folder_refused(self) -> None:
        base = f"{self.base}\0"
        res = self.act([self.lane(worktree=os.path.join(base, "L1"))], worktrees=base)
        self.assertEqual(res.outcomes["L1"], m.Outcome("refused", "path unreadable: ValueError"))
        self.assertEqual(self.log, [])

    def test_neg_callback_cannot_change_a_later_entry(self) -> None:
        plan = [self.lane("L1"), self.lane("L2", commits=[C1, H], on_main=[H]),
                self.lane("L3", verdict="preserve"), self.lane("L4")]

        def probe(worktree: str, branch: str) -> Any:
            plan[1]["on_main"].append(C1)
            plan[2]["verdict"] = "remove"
            plan[3].update(worktree=str(self.base / "L3"), branch="main")
            return self.probe(worktree, branch)
        res = m.act(plan, lambda g: g == "R21", probe, self.remove, worktrees=str(self.base))
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed", "kept", "kept", "removed"])
        self.assertIn("not on main: bbbb", res.outcomes["L2"].reason)
        self.assertEqual(res.outcomes["L3"].reason, "plan says preserve")
        self.assertEqual([what for kind, what in self.log if kind == "remove"],
                         ["L1 worktree-L1", "L4 worktree-L4"])

    def test_entry_of_the_real_planner_is_removed(self) -> None:
        self.base = self.tmp / ".claude" / "worktrees"
        self.base.mkdir(parents=True)
        now = datetime(2026, 12, 22, tzinfo=UTC)
        entries = [self.lane("L1", commits=[C1, H], on_main=[C1, H]), self.lane("L2", on_main=[])]
        ends = {"status": min(n6_cleanup.DONE), "finished_ts": (now - timedelta(days=9)).isoformat()}
        proof = {"report": True, "receipt": "x", "merged": True}
        planned = n6_cleanup.plan(
            [{**entries[0], **ends}, {**entries[1], **ends, "head": OTHER}], frozenset({C1, H}),
            {"L1": proof, "L2": proof}, clock=lambda: now, timeout=timedelta(days=1), root=str(self.tmp))
        for entry in entries:
            entry["verdict"] = planned[entry["lane"]].verdict
        res = self.act(entries)
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed", "kept"], planned)
        self.assertEqual(res.outcomes["L2"].reason, "plan says preserve")
        self.assertEqual([p.name for p in self.base.iterdir()], ["L2"])

    def test_parent_differs_refused(self) -> None:
        base = str(self.base)
        for parent in (base.upper(), base.swapcase(), base + "x", str(self.base.parent), os.path.join(base, "L1")):
            with self.subTest(parent=parent):
                self.assertKept(self.lane(worktree=os.path.join(parent, "L1")), "refused", "not <worktrees>")
                self.assertTrue((self.base / "L1").is_dir())
        self.assertEqual(self.act([self.lane()]).outcomes["L1"].action, "removed")

    def inside(self, *parts: str, text: str | None = "gitdir: x") -> dict[str, Any]:
        """The entry of L1 with its own ``.git`` file and one more file (folder when ``text`` is None) below."""
        entry, at = self.lane("L1"), self.base.joinpath("L1", *parts)
        (self.base / "L1" / ".git").write_text("gitdir: own", encoding="utf-8")
        at.parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            at.mkdir()
        else:
            at.write_text(text, encoding="utf-8")
        return entry

    def swept(self, worktree: str, branch: str) -> Any:
        """A remove that deletes the whole tree, as git does with ignored files."""
        self.log.append(("remove", f"{Path(worktree).name} {branch}"))
        shutil.rmtree(worktree)
        return True

    def sweep(self, entry: dict[str, Any]) -> m.Outcome:
        self.log.clear()
        return m.act([entry], lambda _g: True, self.probe, self.swept, worktrees=str(self.base)).outcomes["L1"]

    def assertInside(self, entry: dict[str, Any], reason: str) -> None:
        out = self.sweep(entry)
        self.assertEqual(out.action, "refused", out.reason)
        self.assertIn(reason, out.reason)
        self.assertEqual(self.log, [("probe", "L1")] * 2)  # both looks were fine: only the walk refuses
        self.assertTrue((self.base / "L1").is_dir())

    def test_neg_a_git_file_below_the_lane_folder_refuses(self) -> None:
        for parts in (("N1", ".git"), ("a", "b", "c", "N1", ".git"), ("N2", ".GIT"), ("N3", ".Git")):
            with self.subTest(parts=parts):
                entry = self.inside(*parts)
                self.assertInside(entry, f"another worktree inside: {os.path.join(*parts)!r}")
                (self.base / "L1").joinpath(*parts).unlink()

    def test_neg_a_git_folder_in_an_ignored_folder_refuses(self) -> None:
        for parts in ((".claude", "worktrees", "N1", ".git"), ("build", ".GIT")):
            with self.subTest(parts=parts):
                entry = self.inside(*parts, text=None)
                (self.base / "L1" / ".gitignore").write_text("build/\n.claude/\n", encoding="utf-8")
                self.assertInside(entry, "another worktree inside: ")
                (self.base / "L1").joinpath(*parts).rmdir()

    def test_neg_a_git_folder_or_link_as_the_lanes_own_refuses(self) -> None:
        entry = self.lane("L1")  # only a plain .git file is a worktree of somebody else's store
        (self.base / "L1" / ".git").mkdir()
        self.assertInside(entry, "another worktree inside: '.git'")
        (self.base / "L1" / ".git").rmdir()
        (self.tmp / "away").mkdir()
        (self.base / "L1" / ".GIT").write_text("gitdir: x", encoding="utf-8")  # git writes its own as .git
        self.assertInside(entry, "another worktree inside: '.GIT'")
        (self.base / "L1" / ".GIT").unlink()
        self.link(self.tmp / "away", str(self.base / "L1" / ".git"))
        self.assertInside(entry, "another worktree inside: '.git'")

    def test_neg_a_worktree_moved_by_hand_below_the_lane_refuses(self) -> None:
        """Real git: the moved worktree is listed at its old path, prunable, so its entry is no doubt."""
        repo = Path(os.path.realpath(self.tmp)) / "repo"
        self.base, old = repo / ".claude" / "worktrees", repo.parent / "review" / "N1"
        repo.mkdir()
        self.git(repo, "init", "-q")
        self.git(repo, "commit", "-q", "--allow-empty", "-m", "c")
        self.git(repo, "worktree", "add", "-q", "-b", "worktree-L1", str(self.base / "L1"))
        self.git(repo, "worktree", "add", "-q", "-b", "worktree-N1", str(old))
        (old / "unsaved.txt").write_text("work", encoding="utf-8")
        new = self.base / "L1" / "scratch" / "N1"
        new.parent.mkdir()
        old.rename(new)
        listed = self.git(repo, "worktree", "list", "--porcelain").split("\n\n")
        self.assertEqual([("prunable" in block) for block in listed if "/N1\n" in block], [True], listed)
        entry = {**self.inner(old), "prunable": True}
        res = m.act([self.lane("L1"), entry], lambda _g: True, self.probe, self.swept, worktrees=str(self.base))
        self.assertEqual(res.outcomes["L1"].action, "refused", res.outcomes)
        self.assertIn("another worktree inside", res.outcomes["L1"].reason)
        self.assertEqual((new / "unsaved.txt").read_text(encoding="utf-8"), "work")

    def test_neg_an_unlistable_folder_refuses(self) -> None:
        entry, real = self.inside("a", "b", "x.txt"), os.scandir
        for at in (self.base / "L1", self.base / "L1" / "a" / "b"):
            for error in (PermissionError, FileNotFoundError, OSError):
                def scandir(path: Any, at: Path = at, error: type[OSError] = error) -> Any:
                    if Path(path) == at:
                        raise error("no")
                    return real(path)
                with self.subTest(at=at.name, error=error.__name__), mock.patch.object(os, "scandir", scandir):
                    self.assertInside(entry, f"cannot be listed: {error.__name__}")

    def test_neg_a_reparse_folder_that_is_no_link_refuses(self) -> None:
        entry = self.inside("cloud", "x.txt")
        real = m._is_link
        with mock.patch.object(m, "_is_link", lambda st: not st.st_ino or real(st)):  # a listing has no number
            self.assertInside(entry, "cannot be listed: 'cloud'")

    @unittest.skipUnless(os.name == "nt", "Windows drops a last dot or space and has device names")
    def test_neg_a_folder_windows_cannot_name_refuses(self) -> None:
        entry = self.inside("foo", "x.txt")  # what a listing of "foo." or "foo " would really show
        for name, reason in (("foo.", "cannot be listed: 'foo.'"), ("foo ", "cannot be listed: 'foo '"),
                             ("nul", "Error at 'nul'")):
            with self.subTest(name=name):
                raw = f"\\\\?\\{os.path.realpath(self.base / 'L1')}\\{name}"
                os.makedirs(raw + "\\N1\\.git")
                try:
                    self.assertInside(entry, reason)
                finally:
                    for part in ("\\N1\\.git", "\\N1", ""):
                        if os.path.isdir(raw + part):
                            os.rmdir(raw + part)

    def test_neg_a_junction_is_not_followed(self) -> None:
        away = self.tmp / "away"
        (away / "N1" / ".git").mkdir(parents=True)
        entry, seen, real = self.inside("x.txt"), list[str](), os.scandir
        self.link(away, str(self.base / "L1" / "out"))
        self.link(self.base / "L1", str(self.base / "L1" / "loop"))

        def scandir(path: Any) -> Any:
            seen.append(str(path))
            return real(path)
        self.stays.add("L1")
        with mock.patch.object(os, "scandir", scandir):
            self.act([entry])
        self.assertEqual(seen, [str(self.base / "L1")])  # neither link was opened
        self.assertIn(("remove", "L1 worktree-L1"), self.log)  # and what is behind them is not inside

    def test_neg_a_lane_folder_above_the_entry_limit_refuses(self) -> None:
        self.assertEqual((m._ENTRIES, m._SECONDS), (200_000, 20))
        entry = self.inside("a", "x.txt")  # .git, a, a/x.txt
        with mock.patch.object(m, "_ENTRIES", 2):
            self.assertInside(entry, "too many entries")
        with mock.patch.object(m, "_ENTRIES", 3):
            self.assertEqual(self.sweep(entry).action, "removed")

    def test_neg_a_walk_above_the_time_limit_refuses(self) -> None:
        entry = self.inside("a", "x.txt")
        for late in range(1, 6):  # whichever look at the clock is the late one
            with self.subTest(late=late):
                ticks = iter([100.0] * late + [120.1] * 50)
                with mock.patch.object(m, "_clock", lambda ticks=ticks: next(ticks)):
                    self.assertInside(entry, "too slow")
        ticks = iter([100.0] + [120.0] * 50)
        with mock.patch.object(m, "_clock", lambda: next(ticks)):
            self.assertEqual(self.sweep(entry).action, "removed")

    def test_neg_folder_replaced_during_the_walk_refused(self) -> None:
        entry, real = self.lane("L1"), os.scandir

        def scandir(path: Any) -> Any:
            found = real(path)
            if not (self.base / "old").exists():
                found.close()
                (self.base / "L1").rename(self.base / "old")
                (self.base / "L1").mkdir()
                return real(self.base / "old")
            return found
        with mock.patch.object(os, "scandir", scandir):
            self.assertInside(entry, "another folder is there now than before the probe")

    def test_an_ordinary_lane_folder_is_removed(self) -> None:
        entry = self.inside("jarvis", "sub", "x.py")
        for name in (".gitignore", ".gitattributes", "x.git", "git", ".git.txt"):
            (self.base / "L1" / "jarvis" / name).write_text("x", encoding="utf-8")
        (self.base / "L1" / ".github").mkdir()
        self.assertEqual(self.sweep(entry).action, "removed")
        self.assertFalse((self.base / "L1").exists())

    def test_neg_a_file_at_another_entrys_path_refuses(self) -> None:
        other = self.tmp / "o" / "N1"
        other.parent.mkdir()
        other.write_text("not a folder", encoding="utf-8")
        for over in ({}, {"prunable": True}, {"prunable": False}):
            for turn in (1, -1):
                with self.subTest(over=over, turn=turn):
                    res = self.act([self.lane("L1"), {**self.inner(other), **over}][::turn])
                    self.assertEqual(res.outcomes["L1"], m.Outcome(
                        "refused", self.LOST.reason + ": it is not a folder"))
        self.assertEqual(self.log, [])

    def test_module_is_not_wired(self) -> None:
        root = Path(m.__file__).resolve().parents[1]
        users = [p.relative_to(root).as_posix() for folder in ("jarvis", "scripts") for p in (root / folder).rglob("*.py")
                 if p.name != "n6_act_clean.py" and "n6_act_clean" in p.read_text("utf-8", "replace")]
        # only the cede adapter table, which nothing uses (test_n6_cede.test_nothing_uses_it_yet)
        self.assertEqual(users, ["scripts/n6_cede.py"])


if __name__ == "__main__":
    unittest.main()
