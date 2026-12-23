# pyright: strict
"""N6ACTREAD1: R26 act step. Forwards N6's verdict about one report, once, NOT wired.

Nothing in scripts/ or jarvis/ calls this yet. ``act`` does nothing unless the injected
``taken_over`` check answers exactly ``True`` for group ``R26`` (fail closed). The caller injects
``judge`` (``jarvis.n6_reader2.compare``) and ``forward``, which puts a ``Verdict`` where the
conveyor's own reading goes and answers ``True`` (it is there) or ``False`` (it is not).

``Report`` holds words and the hash of the bytes they were read from, never report text. The file
is opened only to hash it; its text is in no reason, receipt or verdict.

Last steps, in order: judge, claim the receipt, hash the report, forward. The receipt is an
exclusive create in ``receipts``, named by lane and hash, so one report is forwarded at most once
across calls and processes that use the same folder. It is given back only when it is certain that
nothing was forwarded: the report changed or cannot be read, or ``forward`` said ``False``. When
``forward`` raises or answers anything else nobody knows, so the receipt stays, for a person.

N6's word must be the word the lane status stands for, and ``pass`` needs the reader's ``pass``
too: a hold never becomes a pass here, whatever the judge says. ``Verdict`` carries both words, so
a reader's ``needs_salih`` is not lost behind N6's ``blocked``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal, NamedTuple, cast

from jarvis import n6_act_power
from jarvis.n6_act_power import _bad_folder  # pyright: ignore[reportPrivateUsage]
from jarvis.n6_reader import n6_kind, valid

GROUP = "R26"
MAX_BYTES = 1 << 20  # the conveyor's REPORT_PIN_MAX: a bigger report is not hashed
_SHA = re.compile(r"[0-9a-f]{64}")


class Report(NamedTuple):
    """One finished lane's report. ``lane`` is the lane name its file ``path`` is named by,
    ``sha256`` the hash of the bytes ``kind`` (the reader's word) and ``status`` came from."""

    lane: str
    path: str
    sha256: str
    kind: str
    status: str


class Verdict(NamedTuple):
    """What ``forward`` gets: N6's word ``kind`` and the reader's word for one report."""

    lane: str
    sha256: str
    kind: str
    reader: str


class Act(NamedTuple):
    """``unknown``: the verdict may have been forwarded; the receipt stays."""

    outcome: Literal["forwarded", "nothing", "refused", "unknown"]
    reason: str


def _refused(reason: str) -> Act:
    return Act("refused", reason)


def _bad_report(r: Report) -> str | None:
    """Why ``r`` cannot name one report and its words, else None. Exact types come first."""
    if any(type(field) is not str for field in r):
        return "report not exact"
    if not valid({"report": r.lane, "kind": r.kind, "status": r.status}):
        return "report words not known"
    if not _SHA.fullmatch(r.sha256):
        return "report hash not known"
    if Path(r.path).name != f"{r.lane}.md":  # another lane's report
        return "report file is not the lane's"
    return None


def _word(answer: object, r: Report) -> tuple[str | None, str]:
    """(N6's word, "") when ``answer`` is a verdict about ``r``, else (None, why)."""
    if type(answer) is not tuple:
        return None, "verdict not exact"
    parts = cast(tuple[object, ...], answer)
    if len(parts) != 3 or any(type(part) is not str for part in parts):
        return None, "verdict not exact"
    verdict, word, reader = cast(tuple[str, str, str], parts)
    if verdict not in ("agree", "disagree"):
        return None, "verdict not known"
    if reader != r.kind or word != n6_kind(r.status):
        return None, "verdict for another report"
    if word == "pass" and (verdict, reader) != ("agree", "pass"):
        return None, "pass not certain"
    return word, ""


def _changed(r: Report) -> str | None:
    """Why the file is not, right now, the bytes ``r`` names, else None."""
    path = Path(r.path)
    try:
        if _bad_folder(path):  # its reasons speak of the receipt folder
            return "report path is relative, remote, linked or ends in a space or dot"
        if not stat.S_ISREG(n6_act_power._lstat(path).st_mode):  # pyright: ignore[reportPrivateUsage]
            return "report is not a file"
        with open(path, "rb") as f:
            raw = f.read(MAX_BYTES + 1)
    except (OSError, ValueError) as exc:  # ValueError: a NUL in the path
        return f"report not readable: {type(exc).__name__}"
    if len(raw) > MAX_BYTES:
        return "report too big"
    return None if hashlib.sha256(raw).hexdigest() == r.sha256 else "report changed"


def _claim(receipt: Path, text: str) -> str | None:
    """Reserve the one forward; why it cannot be reserved, else None."""
    try:
        with open(receipt, "x", encoding="utf-8") as f:
            f.write(text)
    except FileExistsError:
        return "already forwarded or in doubt"
    except OSError as exc:  # a half-written receipt stays: never forwarded, a person clears it
        return f"receipt not written: {type(exc).__name__}"
    return None


def _release(receipt: Path, reason: str) -> Act:
    """Nothing was forwarded: give the receipt back so that a later call can try again."""
    try:
        os.unlink(receipt)
    except OSError as exc:
        return _refused(f"{reason}; receipt not released: {type(exc).__name__}")
    return _refused(reason)


def act(report: object, *, taken_over: Callable[[str], object], judge: Callable[[dict[str, Any]], object],
        forward: Callable[[Verdict], object], receipts: Path | str) -> Act:
    """Forward N6's verdict about ``report`` at most once. No ``Exception`` leaves this call. A
    ``BaseException`` from a callback (``asyncio.CancelledError``) does: from ``forward`` the verdict
    may be there already, so the receipt stays."""
    try:
        return _act(report, taken_over, judge, forward, Path(receipts))
    except Exception as exc:  # noqa: BLE001 - last net: typed refusal, never a crash
        return _refused(f"refused: {type(exc).__name__}")


def _act(report: object, taken_over: Callable[[str], object], judge: Callable[[dict[str, Any]], object],
         forward: Callable[[Verdict], object], receipts: Path) -> Act:
    if taken_over(GROUP) is not True:
        return Act("nothing", f"not taken over: {GROUP}")
    if type(report) is not Report:  # exact: a subclass can answer differently on each read
        return _refused("report not exact")
    if why := _bad_report(report) or _bad_folder(receipts):
        return _refused(why)
    try:
        answer = judge({"report": report.lane, "kind": report.kind, "status": report.status})
    except Exception as exc:  # noqa: BLE001 - a failing judge has no verdict
        return _refused(f"judge failed: {type(exc).__name__}")
    if answer is None:
        return Act("nothing", "not judged")
    word, why = _word(answer, report)
    if word is None:
        return _refused(why)
    # lower: Windows opens one file under every spelling of the lane's name
    key = hashlib.sha256(f"{report.lane.lower()}\n{report.sha256}".encode()).hexdigest()
    receipt = receipts / f"{key}.json"
    text = json.dumps({"group": GROUP, "lane": report.lane, "sha256": report.sha256, "kind": word})
    if why := _claim(receipt, text):
        return _refused(why)
    if why := _changed(report):
        return _release(receipt, why)
    try:
        done = forward(Verdict(report.lane, report.sha256, word, report.kind))
    except Exception as exc:  # noqa: BLE001 - it may have been forwarded before it failed
        return Act("unknown", f"forward failed: {type(exc).__name__}")
    if done is False:
        return _release(receipt, "not forwarded")
    return Act("forwarded", word) if done is True else Act("unknown", "forward gave no clear answer")
