"""N6ACTCLEAN1: R21 act step removes exactly the planned worktrees, each re-checked just before."""

from __future__ import annotations

import os
import tempfile
import unittest
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

from jarvis import n6_act_clean as m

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


class ActCleanTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.base = self.tmp / "wts"
        self.base.mkdir()
        self.log: list[tuple[str, str]] = []
        self.state: dict[str, dict[str, Any]] = {}
        self.failing: dict[str, Any] = {}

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
        self.assertEqual(self.log, [("probe", "L1"), ("remove", "L1 worktree-L1")])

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
        for bad in ({"extra": 1}, {"clean": "yes"}, {"running": 0}, {"head": "x"}, {"branch": None}):
            self.state["L1"] = bad
            self.assertKept(self.lane(), "kept", "probe unreadable")
        self.assertEqual(self.log, [])

    def test_neg_malformed_input_refused(self) -> None:
        for plan in ({"L1": self.lane()}, "L1", None):
            self.assertFalse(self.act(plan).acted)
        self.assertFalse(self.act([self.lane()], worktrees=None).acted)
        entry = self.lane()
        del entry["on_main"]
        self.assertKept({**entry, "lane": "L1"}, "refused", "malformed entry")
        self.assertKept(self.lane(head="x"), "refused", "malformed entry")
        self.assertKept(self.lane(branch=None), "refused", "malformed entry")
        self.assertEqual(self.log, [])

    def test_neg_remove_failure_stops_that_entry_only(self) -> None:
        self.failing = {"L1": OSError("locked"), "L2": False}
        res = self.act([self.lane("L1"), self.lane("L2"), self.lane("L3")])
        self.assertEqual(res.outcomes["L1"], m.Outcome("kept", "remove failed: raised OSError"))
        self.assertEqual(res.outcomes["L2"], m.Outcome("kept", "remove failed: returned False"))
        self.assertEqual(res.outcomes["L3"].action, "removed")

    def test_neg_only_true_counts_as_removed(self) -> None:
        for answer in (1, "error", None, [True], 0):
            self.failing = {"L1": answer}
            res = self.act([self.lane("L1")])
            self.assertEqual(res.outcomes["L1"], m.Outcome("kept", f"remove failed: returned {answer!r}"))

    def test_neg_raising_entry_keeps_the_record_of_the_others(self) -> None:
        res = self.act([self.lane("L1"), _Raising(), self.lane("L2")])
        self.assertTrue(res.acted)
        self.assertEqual(res.outcomes["#1"], m.Outcome("kept", "check raised ValueError"))
        self.assertEqual([res.outcomes[k].action for k in ("L1", "L2")], ["removed", "removed"])

    def test_planned_lane_removed(self) -> None:
        plan = [self.lane("L1"), self.lane("L2", commits=[C1, H], on_main=[C1, H]),
                self.lane("L3", verdict="preserve")]
        res = self.act(plan)
        self.assertTrue(res.acted)
        self.assertEqual([o.action for o in res.outcomes.values()], ["removed", "removed", "kept"])
        # one at a time: each entry is probed just before its own removal, with the plan's branch
        self.assertEqual(self.log, [("probe", "L1"), ("remove", "L1 worktree-L1"),
                                    ("probe", "L2"), ("remove", "L2 worktree-L2")])

    def test_duplicate_lane_keeps_both_outcomes(self) -> None:
        res = self.act([self.lane("L1"), self.lane("L1", verdict="preserve")])
        self.assertEqual(res.outcomes, {"L1": m.Outcome("removed", "re-checked and removed"),
                                        "#1": m.Outcome("kept", "plan says preserve")})

    def test_module_is_not_wired(self) -> None:
        root = Path(m.__file__).resolve().parents[1]
        users = [p for folder in ("jarvis", "scripts") for p in (root / folder).rglob("*.py")
                 if p.name != "n6_act_clean.py" and "n6_act_clean" in p.read_text("utf-8", "replace")]
        self.assertEqual(users, [])


if __name__ == "__main__":
    unittest.main()
