"""N6TRAINBLAME1: which one member made a red train red? A pure function, evidence or "not known".

``blame(kind, ids, members, elsewhere)`` returns the tuple ``(member, tier, file)`` or
``NotKnown(reason)`` with a reason from ``REASONS``. It reads no file and no clock, starts
nothing and never raises on bad input. Nothing in the app imports this module.

kind       the red kind; only a red of tests ("test" local, "ci" on CI) can name a member
ids        failing test ids, "tests.test_x[.Class[.test_name]]"; the whole list, never a cut one
members    {member name: [changed files, as git prints them]}, every member of the train
elsewhere  [(failing ids, member names)], one row per OTHER train that was red in the 7 days
           before this one. The caller picks the days. () says "looked, there was none";
           left out it is None, "not looked", and then nobody is named.

Tiers: E1 the member changed tests/test_x.py; E2 it changed a Python file with the stem x.
One member must explain every failing module and nobody else may touch a file of that stem,
Python or not. The tier returned is the weakest one needed, the file is the first of that tier.
"""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, NamedTuple

KINDS = frozenset({"test", "ci"})
REASONS = (
    "not_a_test_red", "bad_ids", "no_ids", "bad_members", "no_history", "bad_history",
    "unmapped_id", "file_shared", "two_members", "red_elsewhere",
)
_TEST_ID = re.compile(
    r"tests\.test_[a-z0-9_]{1,80}(?:\.[A-Z][A-Za-z0-9_]{0,80}(?:\.test[A-Za-z0-9_]{0,120})?)?")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


class NotKnown(NamedTuple):
    reason: str  # one of REASONS


def _all_match(raw: Any, pattern: re.Pattern[str]) -> bool:
    return type(raw) in (list, tuple) and all(
        type(item) is str and pattern.fullmatch(item) for item in raw)


def _is_path(raw: Any) -> bool:
    """A repo path as git prints it; a quoted, absolute, dotted or Windows path is not one."""
    return (type(raw) is str and not set(raw) & set('\\:"')
            and not {"", ".", ".."} & set(raw.split("/")))


def _members_ok(raw: Any) -> bool:
    """A member without files counts as unreadable: nobody can say what it did not touch."""
    return type(raw) is dict and all(
        type(name) is str and _NAME.fullmatch(name)
        and type(files) in (list, tuple) and files and all(map(_is_path, files))
        for name, files in raw.items())


def _history_ok(raw: Any) -> bool:
    return type(raw) in (list, tuple) and all(
        type(row) in (list, tuple) and len(row) == 2
        and _all_match(row[0], _TEST_ID) and _all_match(row[1], _NAME)
        for row in raw)


def _overlap(ours: set[str], theirs: set[str]) -> bool:
    """True when an id of one side is, or lies inside, an id of the other (module, class, test)."""
    def with_parents(ids: set[str]) -> set[str]:
        return {".".join(parts[:n]) for i in ids for parts in [i.split(".")]
                for n in range(2, len(parts) + 1)}
    return bool(with_parents(ours) & theirs or with_parents(theirs) & ours)


def blame(kind: Any, ids: Any, members: Any,
          elsewhere: Any = None) -> tuple[str, str, str] | NotKnown:
    """The one member that explains every failing id, with the file that says so."""
    if type(kind) is not str or kind not in KINDS:
        return NotKnown("not_a_test_red")
    if not _all_match(ids, _TEST_ID):
        return NotKnown("bad_ids")
    if not ids:
        return NotKnown("no_ids")
    if not _members_ok(members):
        return NotKnown("bad_members")
    if elsewhere is None:
        return NotKnown("no_history")
    if not _history_ok(elsewhere):
        return NotKnown("bad_history")
    failing: set[str] = set(ids)
    touched = {(name, file) for name, files in members.items()
               for file in files}
    hits: set[tuple[str, str]] = set()
    evidence: list[tuple[str, str]] = []
    for module in sorted({i.split(".")[1] for i in failing}):
        own_test, stem = f"tests/{module}.py", module.removeprefix("test_")
        found = {(name, file) for name, file in touched
                 if file == own_test or PurePosixPath(file).stem == stem}
        tiers = sorted(("E1" if file == own_test else "E2", file)
                       for _, file in found if file.endswith(".py"))
        if not tiers:
            return NotKnown("unmapped_id")
        evidence.append(tiers[0])
        hits |= found
    if len({file for _, file in hits}) < len(hits):
        return NotKnown("file_shared")
    names = {name for name, _ in hits}
    if len(names) > 1:
        return NotKnown("two_members")
    member = names.pop()
    if any(member not in row[1] and _overlap(failing, set(row[0]))
           for row in elsewhere):
        return NotKnown("red_elsewhere")
    weakest = max(tier for tier, _ in evidence)
    return member, weakest, next(file for tier, file in evidence if tier == weakest)
