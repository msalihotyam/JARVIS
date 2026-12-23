"""N6PUSHWIRE1: collect what n6_pushjudge.judge_push needs about one candidate of main.

The conveyor calls judge_candidate right before its push of main. The facts are read again. All
writes go below `box`, the caller's folder for this one call; it is an observation, never a permission.
"""
from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from jarvis.n6_pushjudge import CI_PENDING_KEYS, CI_ROW_KEYS, MAX_KEY_FILE_BYTES, Candidate, judge_push

Cmd = Callable[[list[str]], tuple[int, str]]
EVENTS_TAIL_BYTES, EVENTS_LINE_BYTES = 64 * 1024 * 1024, 64 * 1024
# "fix(input): PPINPUT1 exact types": the slice id is upper case and holds a digit
_AUTHOR_RE = re.compile(r"[a-z]+(?:\([^)]*\))?!?: ((?=\S*[0-9])[A-Z][A-Z0-9._-]+)(?!\S)")


def judge_candidate(cmd: Cmd, root: Path, box: Path, key1: Path, now: Callable[[], object]) -> None:
    """Leave box/out/<sha>.json for the candidate that `key1` (push-<sha>-<ci>) names.
    Never raises: when git, key 1 or the event log cannot be read there is no receipt."""
    try:
        _judge(cmd, root, box, key1, now)
    except Exception:  # noqa: BLE001 - an observation; the missing receipt is the trace
        pass


def _judge(cmd: Cmd, root: Path, box: Path, key1: Path, now: Callable[[], object]) -> None:
    def git(*args: str) -> str:
        rc, out = cmd(["git", *args])
        if rc != 0:
            raise RuntimeError("git " + args[0])
        return out

    def schema(rev: str) -> list[str]:
        text = git("show", f"{rev}:jarvis/memory.py")
        return [x.rstrip() for x in text.splitlines() if x.lstrip().startswith("SCHEMA_VERSION")]

    sha, ci = key1.name[5:45], key1.name[46:]
    main = git("rev-parse", "--verify", "refs/remotes/origin/main").strip()
    seconds, _, subject = git("show", "-s", "--format=%ct%n%s", sha).partition("\n")
    author = _AUTHOR_RE.match(subject)  # shortcut: of the tip only, not of every commit after main
    key2 = {"sha": sha, "main": main, "author_lane": author.group(1) if author else "",
            "commit_time": int(seconds),
            "fast_forward": cmd(["git", "merge-base", "--is-ancestor", main, sha])[0] == 0,
            "schema_main": schema(main), "schema_candidate": schema(sha)}
    row, pending = _ci_rows(root / "build" / "conveyor" / "events.jsonl", sha, ci)
    diff = git("diff-tree", "-r", "-z", "--raw", "--no-renames", main, sha).encode("utf-8")  # U+FFFD: refused
    tree = git("ls-tree", "-r", "-z", sha).encode("utf-8")
    (inbox := box / "in").mkdir()
    (out := box / "out").mkdir()
    with key1.open("rb") as f:
        (inbox / key1.name).write_bytes(f.read(MAX_KEY_FILE_BYTES + 1))  # one more: the judge refuses it
    (inbox / f"key2-{sha}.json").write_text(json.dumps(key2), encoding="utf-8")
    judge_push(root, inbox, out, Candidate(sha, main, ci, row, pending, diff, tree), now)


def _ci_rows(log: Path, sha: str, ci: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The last ci_result of `sha` on ci/<ci> and the ci_pending it answers, or (None, None)."""
    pending: dict[Any, dict[str, Any]] = {}
    found: tuple[dict[str, Any] | None, dict[str, Any] | None] = (None, None)
    with log.open("rb") as f:
        f.seek(max(0, log.stat().st_size - EVENTS_TAIL_BYTES))  # a cut first line does not parse
        for line in f:
            if len(line) > EVENTS_LINE_BYTES or b'"ci_' not in line:
                continue
            try:
                row = json.loads(line.decode("utf-8"))
                if row["event"] == "ci_pending":
                    pending[row["lane"]] = {k: row[k] for k in CI_PENDING_KEYS}
                elif row["event"] == "ci_result" and row["sha"] == sha:
                    asked = pending[row["lane"]]
                    if asked["branch"] == "ci/" + ci:
                        found = {k: row[k] for k in CI_ROW_KEYS}, asked
            except (ValueError, KeyError, TypeError, RecursionError):
                pass
    return found
