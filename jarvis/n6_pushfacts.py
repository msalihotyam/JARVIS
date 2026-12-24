"""N6PUSHWIRE1: leave N6's own judgement of one candidate right before the conveyor pushes main.

The receipt is compared with the conveyor's gate, so both must have seen the same evidence: the
gate hands over what it used (candidate, main, CI answer, train), and a fact that is not at hand,
unreadable or of the wrong type means no receipt, never a refusal. Commit subjects are not read.

The push gate's own facts (n6_pushgate.FACT_KEYS) are put together here and must pass its
facts_refusal, or there is no receipt. Where each one comes from:
- train_start: the manifest of the train the gate names; it must be the main the gate read.
- pause, breaker, ci_scope, ci_branch: the gate hands over the values it used. ci_branch is the
  branch in the lane's own CI record for this sha, None when it has none. Nothing here fills in
  for one that is missing.
A receipt is an observation, never a permission.
"""
from __future__ import annotations

import json
import math
import os
import re
import stat
import tempfile
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from jarvis.n6_ffrehearse import _linked  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_pushgate import (
    _LANE_RE,  # pyright: ignore[reportPrivateUsage]
    _SHA_RE,  # pyright: ignore[reportPrivateUsage]
    FACT_KEYS,
    facts_refusal,
    key1_refusal,
)
from jarvis.n6_pushjudge import (
    Candidate,
    Outcome,
    _check_folder,  # pyright: ignore[reportPrivateUsage]
    _read,  # pyright: ignore[reportPrivateUsage]
    judge_push,
)

Cmd = Callable[[list[str]], tuple[int, str]]
FACTS = frozenset({"sha", "main", "ci", "train", "state", "url"})  # what the gate hands over, all str, and
GATE_FACTS = frozenset(FACT_KEYS) - {"train_start"}  # these, which facts_refusal checks
MAX_MANIFEST_BYTES = 1 << 20
# refusals that say the judge could not read what it was given (a file in `box`, git output that is cut or
# contradicts itself), not that a rule does not hold; the ends are fixed, so a path name cannot imitate one
_UNREAD_RE = re.compile(
    r"judge error: .*|key [12] (?:missing|unreadable|changed while it was opened)|path check: (?:"
    r"nothing to push: empty diff|(?:diff|ls)-tree (?:input too large|has a duplicate path|record malformed(?: or unknown status)?"
    r"|input truncated: (?:no NUL terminator|incomplete record)|modes do not fit the status|mode is not a tree mode)"
    r"|.*: (?:deleted path is still in|changed path missing from|diff mode differs from) the candidate tree)")


class NoReceipt(Exception):
    """There is no receipt for this push; the message is the reason."""


def leave_receipt(cmd: Cmd, root: Path, key1: Path, sha: str, facts: object, now: Callable[[], object],
                  limit: float) -> None:
    """Put build/n6/ffpush/<sha>.json in place, the verdict of this attempt, or raise with the reason.

    An earlier attempt's receipt is removed first: no verdict is better than a stale one. The judge
    has `limit` seconds and writes only into `box`; the move is made here, so a late judge never
    leaves a receipt after the push."""
    if not _SHA_RE.fullmatch(sha):
        raise NoReceipt("candidate sha malformed")
    n6 = root / "build" / "n6"
    receipts = n6 / "ffpush"
    _check_folder(root, n6.parent)
    for folder in (n6, receipts):  # one by one, so no mkdir goes through an unchecked link
        folder.mkdir(exist_ok=True)
        _check_folder(root, folder)
    (receipts / f"{sha}.json").unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix=".ffpush-", dir=n6, ignore_cleanup_errors=True) as box:
        answers: list[Outcome | Exception] = []

        def work() -> None:
            try:
                answers.append(_judge(cmd, root, Path(box), key1, sha, facts, now))
            except Exception as exc:  # noqa: BLE001 - raised again below, by the waiting thread
                answers.append(exc)

        job = threading.Thread(target=work, daemon=True)
        job.start()
        job.join(limit)
        if job.is_alive():
            raise NoReceipt(f"the judge is slower than {limit} s")
        if not answers:
            raise NoReceipt("the judge gave no answer")
        outcome = answers[0]
        if isinstance(outcome, Exception):
            raise outcome
        if outcome.written is not True or (outcome.status != "pass" and _UNREAD_RE.fullmatch(outcome.reason)):
            raise NoReceipt("no verified receipt: " + outcome.reason)
        _check_folder(root, receipts)
        os.replace(Path(box) / "out" / f"{sha}.json", receipts / f"{sha}.json")


def _judge(cmd: Cmd, root: Path, box: Path, key1: Path, sha: str, facts: object, now: Callable[[], object]) -> Outcome:
    def git(*args: str) -> str:
        rc, out = cmd(["git", *args])
        if rc != 0:
            raise NoReceipt(f"git {args[0]} rc={rc}")
        return out

    def paths(*args: str) -> bytes:
        text = git(*args)
        if "\ufffd" in text:
            raise NoReceipt(f"git {args[0]}: a path is not UTF-8")
        return text.encode("utf-8")

    def schema(rev: str) -> list[str]:
        text = git("show", f"{rev}:jarvis/memory.py")
        if not text.strip():
            raise NoReceipt("git show: jarvis/memory.py came back empty")
        return [x.rstrip() for x in text.splitlines() if x.lstrip().startswith("SCHEMA_VERSION")]

    # facts_refusal below gets plain keys, so a key that only equals a name is refused here.
    # One copy, taken before now() runs: what is checked here is what the judge gets.
    facts = dict(facts) if type(facts) is dict else None
    if facts is None or any(type(k) is not str for k in facts) or facts.keys() != FACTS | GATE_FACTS \
            or any(type(facts[k]) is not str for k in FACTS):
        raise NoReceipt("the gate handed over no complete facts")
    main, ci, train = facts["main"], facts["ci"], facts["train"]
    if facts["sha"] != sha or key1.name != f"push-{sha}-{ci}" or facts["state"] != "success":
        raise NoReceipt("the gate's facts are for another candidate")
    clock = now()
    if type(clock) not in (int, float) or not math.isfinite(clock):  # type: ignore[arg-type]
        raise NoReceipt("the clock gave no time")
    ts = datetime.fromtimestamp(clock, timezone.utc).isoformat()  # type: ignore[arg-type]
    _check_folder(root, key1.parent)
    record = _read(key1, "key 1")
    if record is None:
        raise NoReceipt("key 1 is gone")
    header = key1_refusal(key1.name, record.encode("utf-8"))[1]  # an invalid one is for the judge to refuse
    start, authors = _authors(root, train, main)
    why = facts_refusal({"train_start": start, **{k: facts[k] for k in GATE_FACTS}}, "ci/" + ci)[0]
    if why:
        raise NoReceipt(why)
    author = header["lane"] if header and header["lane"] in authors else authors[0]  # key 2 has room for one
    seconds = git("show", "-s", "--format=%ct", sha).strip()
    if not re.fullmatch(r"[0-9]{1,12}", seconds):
        raise NoReceipt("commit time unreadable")
    ancestor = cmd(["git", "merge-base", "--is-ancestor", main, sha])[0]
    if ancestor not in (0, 1):
        raise NoReceipt(f"git merge-base rc={ancestor}")
    key2 = {"sha": sha, "main": main, "author_lane": author, "commit_time": int(seconds),
            "fast_forward": ancestor == 0, "schema_main": schema(main), "schema_candidate": schema(sha)}
    pending = {"ts": ts, "event": "ci_pending", "lane": train, "sha": sha, "branch": "ci/" + ci}
    row = {"ts": ts, "event": "ci_result", "lane": train, "sha": sha, "result": facts["state"], "url": facts["url"]}
    diff = paths("diff-tree", "-r", "-z", "--raw", "--no-renames", main, sha)
    tree = paths("ls-tree", "-r", "-z", sha)
    (inbox := box / "in").mkdir()
    (out := box / "out").mkdir()
    (inbox / key1.name).write_bytes(record.encode("utf-8"))
    (inbox / f"key2-{sha}.json").write_text(json.dumps(key2), encoding="utf-8")
    return judge_push(root, inbox, out, Candidate(sha, main, ci, row, pending, diff, tree), lambda: clock)


def _authors(root: Path, train: str, main: str) -> tuple[object, list[str]]:
    """The start sha of the train and the lanes whose commits it carries, from the manifest the conveyor wrote for it."""
    if not _LANE_RE.fullmatch(train):
        raise NoReceipt("the push has no train manifest")
    path = root / "build" / "conveyor" / "trains" / f"{train}.json"
    _check_folder(root, path.parent)
    if not stat.S_ISREG(os.lstat(path).st_mode) or _linked(path):
        raise NoReceipt("train manifest is a link or not a plain file")
    with path.open("rb") as f:
        data = f.read(MAX_MANIFEST_BYTES + 1)
    if len(data) > MAX_MANIFEST_BYTES:
        raise NoReceipt("train manifest is too large")
    manifest: Any = json.loads(data.decode("utf-8"))
    if type(manifest) is not dict or manifest.get("start") != main or manifest.get("id") != train:
        raise NoReceipt("train manifest is for another train or main")
    members = manifest.get("members")
    authors = [m.get("src") if type(m) is dict else None for m in members] if type(members) is list else []
    if not authors or any(type(a) is not str or not _LANE_RE.fullmatch(a) for a in authors):
        raise NoReceipt("train manifest names no author lanes")
    return manifest["start"], authors
