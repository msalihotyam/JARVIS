"""JOBPROC1: one work-run in its own job-object process, or the start-up recovery of open project runs.

Only job_sources.WorkRuns launches this module, by name, through owned_process.launch_owned
(python -I, kill-on-close job object); the service never imports it. The child builds its own
store on the DB path it is given, holds the DRIVERLEASE1 driver lease for the run and checks the
FileStopMarkStore mark at every step boundary. Only the exit code and one report line (a small
JSON file the service validates at byte level) go back; no child text reaches a window.

AC3CHILD1, off in main unless the caller passes the paths: a snapshot file with the run's row and the preview
of its newest checkpoint, written before every step and at the end, and an inbox whose corrections
join the findings of the next worker task. A correction is data for that prompt: it approves nothing.
JOBFEED1: a run started as a program has both on, at the paths of its --inbox and --snapshot flags, and
does not start without them. The redactor is chosen here; no flag names one.
VXPREVIEW1: so is the git runner of that preview (_job_git): it only reads, and only in the project folder of this run.

AC2CHILD1: run as a program it passes the work_provider drive and steps. AC2WIRE2: the grant of a slice is
what run_grant reads in the ledger of the run, and the quota comes from the two files of --usage-status and
--usage-ledger; a run without them has no known quota.

AC7CHILD1, off unless the caller passes ``finish``: the finish step, after the last slice. The end word
then comes from the stored state of the run, and the report may also hold a reason and a count of lost
notices.

AC2LIVEWIRE1, off unless --stage-root, --work-root and --delivery-root are all given: the live ports and the
finish step, always together. Also then nothing live is built or started without the trial mark of this one run
(job_sources.read_trial), so an approved plan without it ends "failed" with a ``live: `` reason, never "done".

TRIALCAUSE1: a live run that failed leaves its cause in the report file: ``error_tail`` about the last program that
failed, ``ports_error`` about an unexpected error in the ports. No piece of the foreign text is ever written: it is
only searched, and what is written are fixed words of our own, names of fixed sets and numbers counted here.
Both are for the operator and stay in that file: job_sources.read_work_report never hands them on.

PROJRESUME1, mode "resume", launched only by one click (job_sources.WorkRuns.resume_trial), never by a boot
or a timer: a build that a restart cut (run INTERRUPTED out of BUILDING) goes on. Its cut slices go back to pending and the run to BUILDING, only while the approval of
the plan still holds; an accepted slice is not touched. Each cut slice leaves a marker that run_usage
counts, so the session it had used stays used. A run the operator stopped is not cut and stays where it is.
Mode "cut" only reads: it names the runs mode "resume" would take now.

PROJPAUSE1, mode "stop", for one click of Salih (no caller yet: the click needs its texts in the window): a run that waits
paused at a stuck slice is ended. It starts nothing. "resume" and "stop" take over the lease of a driver
only when that process is provably dead (``_take_over``).

PROJPAUSE2, mode "again" (flag ``--run``): his "bir daha dene" for the one slice a paused run is stuck at. It
starts nothing: it writes the marker of the round and moves the run to BUILDING in one write, and the child of
mode "run" goes on. The marker is there once for a try of a slice, so a second tap, a restart or a kill never
gives a second round; a slice that is stuck after it ends the run as failed.

E3FACTS1: the report may also hold ``waits``, a list of [run id, word, time in ms]. The word is one of
WAIT_WORDS or "unknown"; the time says when that wait began. No text of a worker, a model or the brief is in it.
A child of mode "run" that ended before it could read the state says "unknown": without ``waits`` the state was
read and the run waits for nothing.
"""
from __future__ import annotations

import builtins
import contextlib
import ctypes
import itertools
import json
import os
import re
import sqlite3
import stat
import sys
import tempfile
import time
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jarvis import job_registry as jr
from jarvis import n6_lease

ENDS = ("done", "interrupted", "busy", "failed", "unknown_run", "no_db", "bad_args", "no_drive",
        "not_waiting", "stopped")  # the last two: only of the door (--finish-only), which then wrote nothing
WAITS = "waits"  # internal, never an end word: a stop that only the finish step may settle
DRIVER_TTL_S = 1800.0  # the work_ports driver lease TTL: one lease file, one driver per run
ROW_LEASE_S = 900.0  # the ledger lease of a target: contracts.MAX_JOB_LEASE, a longer one is refused
RUNS_CAP = 64
REPORT_CAP = 4096  # == job_sources.REPORT_CAP: the reader drops a longer report whole
REASON_CAP = 200  # characters; escaped they stay far below REPORT_CAP
LOST_CAP = 99
TAIL_CAP = 2000  # == work_intake.ERROR_CAP and job_sources.TAIL_CAP: the longest ``error_tail``
MESSAGE_CAP = 300  # characters of the longest ``ports_error``
MARKER = "[metin yazılmadı, yalnız bilinen ipuçları]"
UNKNOWN = "bilinmeyen hata"
PLACES_CAP = 8  # the last places of a traceback: the ones next to the error
_CAUSES = {  # our word: what is searched for in the lower-case text; the match itself is never written
    **{f"HTTP {code}": rf"(?:error|status|http)(?:/\d(?:\.\d)?)?(?:[ _-]?code)?\W{{0,4}}{code}(?!\d)"
                       rf"|(?<!\d){code}\W{{0,3}}(?:error|status|http)"
       for code in (400, 401, 403, 404, 408, 413, 429, 500, 502, 503, 504, 529)},
    "rate limit": r"rate[ _-]?limit", "usage limit": r"usage[ _-]?limit|weekly limit|hit your limit",
    "overloaded": "overloaded", "credit balance": r"credit[ _]balance",
    "prompt is too long": "prompt is too long|context[ _]length|context too long",
    "max tokens": r"max[ _-]?(?:output[ _-]?)?tokens|token limit|tokens exceeded|token maximum",
    "timeout": r"timed[ _-]?out|time-?out", "not logged in": "not logged in",
    "please run /login": "please run /login",
    "invalid api key": r"invalid[ _-](?:x-)?api[ _-]key", "authentication": "authentication",
    "permission denied": r"permission[ _]denied", "access is denied": "access is denied", "EACCES": "eacces",
    "ENOENT": "enoent", "no such file": "no such file", "not found": r"not[ _]found",
    "not recognized": "not recognized", "unknown option": "unknown option", "unknown model": "unknown model",
    "ECONNRESET": "econnreset", "ENOTFOUND": "enotfound(?!error)",  # not in FileNotFoundError
    "ETIMEDOUT": "etimedout", "getaddrinfo": "getaddrinfo", "network": "network|connection (?:error|refused|reset)",
    "certificate": "certificate", "out of memory": "out of memory", "no space left": "no space left",
    "disk full": "disk full",
    "json decode": r"json[ _]?decode", "unexpected token": "unexpected token", "sandbox": "sandbox",
    "not a git repository": "not a git repository", "killed": r"\bkilled\b"}
_ERRORS = (*sorted(name for name, kind in vars(builtins).items()
                   if isinstance(kind, type) and issubclass(kind, BaseException)),
           "TimeoutExpired", "CalledProcessError", "JSONDecodeError")
_OURS = ("work_proc", "work_intake", "work_live_ports", "work_live_boot", "work_live_writer", "work_live_review",
         "work_driver", "job_sources")
_PLACE = re.compile(rf'(?<![\w.-])({"|".join(_OURS)})\.py(?:", line |:)([0-9]{{1,5}})(?!\w)')
# What the operator is told of a run that stands still, by its stored state. ACCEPTING counts only when he
# has something to check himself.
WAIT_WORDS = {"blocked:budget": "blocked", "needs_input": "decision", "awaiting_approval": "decision",
              "accepting": "acceptance"}
UNKNOWN_WAIT = "unknown"  # the state could not be read: the service names a problem and gives no alert
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", re.ASCII)
_BOOT = re.compile(r"[0-9a-f]{16}", re.ASCII)
_ITEM_RUN = re.compile(r"item-([0-9a-f]{16})(?:-[0-9]+)?", re.ASCII)  # the run ids of the intake
BRIEF_CHANGED = "brief_changed"  # the brief is not the one he approved, or the run has no hash to compare it with
LIVE_USD = 5.0  # the claude budget of one writer session
LIVE_SESSION_S = 1800.0  # the longest writer session
LIVE_OUTPUT_CAP = 8 * 1024 * 1024
BY_HAND = "elle bakılacak"  # an example without a command
_RUN_WORDS = {"needs_input": "needs_input", "paused": "paused", "blocked:budget": "paused", "failed": "run_failed"}
_COMMON = ("--mode", "--db", "--state", "--lease-dir", "--boot", "--report")
_PARTS = frozenset(("--inbox", "--snapshot"))
_USAGE = frozenset(("--usage-status", "--usage-ledger"))  # optional: without them the quota is unknown
_LIVE = ("--stage-root", "--work-root", "--delivery-root")  # == job_sources.LIVE_FLAGS; one missing: live is off
_ANSWERS = frozenset(("--answers",))  # only after a tap on an accept card: the file that keeps what he said
_FIRST = frozenset(("--first",))  # optional: the runs a waiting report tells of before the others
_DOOR = frozenset(("--finish-only",))  # the host's own going on, without his click: finish the run, take no slice
_FLAGS = {"recover": frozenset(_COMMON), "waiting": frozenset(_COMMON) | _FIRST,
          "run": frozenset(_COMMON + ("--run", "--job")) | _PARTS | _USAGE | frozenset(_LIVE) | _ANSWERS
          | _DOOR,
          "resume": frozenset(_COMMON + ("--run",)), "cut": frozenset(_COMMON),
          "stop": frozenset(_COMMON + ("--run",)), "again": frozenset(_COMMON + ("--run",))}
RESUMED_CUT = "resumed_cut"  # payload key of the marker a resumed slice leaves; run_usage counts it
LIVE_CLICK = "live_click"  # payload key of the row with the click of a live run's first start; its clock counts on
ONE_MORE = "one_more"  # payload key of the marker of one more round: {"step", "attempt", "cause"}
STUCK_TWICE = "stuck_twice"  # payload key of the row that ends a run whose one more round stuck too
OPEN_AT_PAUSE = "open_at_pause"  # the ids of his sentences nobody had read when the run paused
BACK_TO_PAUSE = "back_to_pause"  # payload key of the two moves that put a paused run back after a restart
HIS_WORD = "Kullanıcı bir daha denenmesine karar verdi. Son bulgu: "  # the cause without a sentence of his
WAITING_CAP = 8  # runs in one report of the mode "waiting"; job_sources.REPORT_CAP holds them


def _pairs(argv):
    """{flag: value} when argv is exactly one known flag set with non-empty values, else None.

    A run that lacks one of _PARTS still parses, so that _values_ok can refuse it in the report. One that
    lacks _USAGE is whole: its quota is unknown. One that lacks a root of _LIVE is whole too: live is off."""
    if type(argv) is not list or len(argv) % 2 or not all(type(a) is str for a in argv):
        return None
    pairs = dict(zip(argv[0::2], argv[1::2]))
    flags = _FLAGS.get(pairs.get("--mode"))
    free = _PARTS | _USAGE | set(_LIVE) | _ANSWERS | _FIRST | _DOOR
    if flags is None or len(pairs) * 2 != len(argv) or set(pairs) | (flags & free) != flags:
        return None
    if any(not v or "\x00" in v for v in pairs.values()) or not pairs["--report"].endswith(".json"):
        return None
    return pairs


def _values_ok(pairs):
    if not _BOOT.fullmatch(pairs["--boot"]):
        return False
    if any(flag in pairs and not Path(pairs[flag]).is_absolute() for flag in _LIVE):
        return False  # the child has no working folder that means anything
    if pairs["--mode"] in ("recover", "cut"):
        return True
    if pairs["--mode"] == "waiting":
        first = _first(pairs)
        return len(first) <= WAITING_CAP and all(_RUN_ID.fullmatch(run) for run in first)
    if _RUN_ID.fullmatch(pairs["--run"]) is None:
        return False
    return pairs["--mode"] in ("resume", "stop", "again") or (
        jr._id_ok(pairs["--job"]) and _parts_ok(pairs) and _answers_ok(pairs)
        and pairs.get("--finish-only", "1") == "1")


def _first(pairs):
    return pairs["--first"].split(",") if "--first" in pairs else []


def _answers_ok(pairs):
    """Without the flag, or with exactly the file that the store keeps for this run."""
    from jarvis.job_sources import answers_path

    return "--answers" not in pairs or pairs["--answers"] == str(answers_path(pairs["--state"], pairs["--run"]))


def _parts_ok(pairs):
    """Both parts are given and name the places job_sources.WorkRuns uses in the state folder.

    A run id has no dot, so <job>.snap.json is never a lease file (<run>.json). The ledger can have any
    name, so the files themselves are compared."""
    folder, job, snapshot = Path(pairs["--state"]) / "work_runs", pairs["--job"], pairs.get("--snapshot")
    if not folder.is_absolute() or pairs.get("--inbox") != str(folder):
        return False  # work_inbox refuses a relative folder: the corrections would be lost without a word
    if not _RUN_ID.fullmatch(job) or snapshot != str(folder / f"{job}.snap.json"):
        return False  # a job id may have ":" or ".", a file name here may not (job_sources.snapshot_path)
    return not _same_file(snapshot, pairs["--db"])


def _same_file(one, other):
    """True when both paths open one file, also when that cannot be told.

    The path text is not enough: realpath keeps a \\\\?\\ prefix and a UNC share, and a hard link has its own
    name. Two equal texts are one file even when it is not there yet. Path comes first because _work opens
    the ledger as a Path: it turns "/" and "\\.\\" after a \\\\?\\ prefix into a name that opens, samefile does not."""
    one, other = str(Path(one)), str(Path(other))
    if os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other)):
        return True
    try:
        return os.path.samefile(one, other)
    except FileNotFoundError:
        return False  # one of them is not there: no snapshot yet, or no ledger (_work ends with no_db)
    except (OSError, ValueError):
        return True


def _since(events, state):
    """When the wait of a run in ``state`` began, or None when no event tells it.

    A crash moves the run to "interrupted" and a resume back to work. Neither is an answer: when the run
    is in the same state again and no slice moved in between, it is still the first wait."""
    since, cut, resumed = None, False, False
    for event in events:
        if event.step_key is not None:
            if resumed:
                since = None  # work was done: a later stop is a new one
            continue
        to = json.loads(event.payload_json).get("to")
        if type(to) is not str:
            continue  # a notice, no move
        if to == state:
            since, cut, resumed = event.at if since is None else since, False, False
        elif to == "interrupted":
            cut = True
        elif cut:
            cut, resumed = False, True
        else:
            since, resumed = None, False
    return since


def _wait(run_id, state, events, his):
    """[run id, word, ms] for a run that waits in ``state``, else None. ``his``: he has a check to do."""
    word = WAIT_WORDS.get(state)
    if word is None or (word == "acceptance" and not his):
        return None
    since = _since(events, state)
    return [run_id, UNKNOWN_WAIT, 0] if since is None else [run_id, word, int(since.timestamp() * 1000)]


def _before_the_crash(events):
    """(state, he had a check to do) of a run that the sweep has just interrupted.

    The driver stores the notice "awaiting_acceptance" once the checks of the program have passed. A cut and
    the way back into ACCEPTING keep it; any other move of the run ends that round, and then it says nothing."""
    last, his = "", False
    for event in events:
        said = json.loads(event.payload_json)
        if event.step_key is None and type(said.get("to")) is str:
            last, his = said.get("from"), his and said["to"] in ("interrupted", "accepting")
        elif event.kind.value == "awaiting_acceptance":
            his = True
    return last, his


def _recovered_waits(memory, runs):
    """The waits of the runs that the start-up sweep interrupted; one that cannot be read is "unknown"."""
    waits = []
    for run_id in runs:
        try:
            events = memory.work_events(run_id)
            state, his = _before_the_crash(events)
            got = _wait(run_id, state, events, his)
        except Exception:  # noqa: BLE001 - one unreadable run must not hide the others
            got = [run_id, UNKNOWN_WAIT, 0]
        if got is not None:
            waits.append(got)
    return waits


def _extras(notes):
    """The optional report keys, in the only form job_sources.read_work_report takes. The reason is not
    redacted: it can quote an example of the brief, as the ledger does. No window shows it."""
    said = notes.get("reason", "")
    if type(said) is not str:  # str() of a deeply nested value can raise, and then no report is written
        said = "the reason is not text"
    reason = "".join(c if c.isprintable() else " " for c in said)[:REASON_CAP]
    lost = min(notes.get("lost_notices", 0), LOST_CAP)
    return {**({"reason": reason} if reason else {}), **({"lost_notices": lost} if lost else {}),
            **{key: notes[key] for key in ("cut", "delivery", "stuck") if key in notes},
            **({"waiting": notes["waiting"]} if notes.get("waiting") else {})}


def _redact(text):
    from jarvis import talk_tg_wire

    return talk_tg_wire.speech_redactor()(text)  # the redactor of the PC speech path


def _causes(text):
    text = text.lower()
    return [cause for cause, form in _CAUSES.items() if re.search(form, text)]


def _capped(head, groups, cap):
    """``head`` and the named groups as one text; whole words go from the end until it fits in ``cap``."""
    while True:
        said = "; ".join([*head, *(f"{name}: {', '.join(words)}" for name, words in groups if words)])
        full = [words for _, words in groups if words]
        if len(said) <= cap or not full:
            return said
        full[-1].pop()


def _hints(data, code):
    """What the report file says about the error bytes of a program: our own words and counted numbers, nothing of
    the text. A hint that is missed costs a hint; there is no word of the text that could leak. Never raises."""
    head = [MARKER, f"çıkış kodu {code if type(code) is int else 'yok'}", f"{len(data)} bayt"]
    try:
        text = data.decode("utf-8", "replace")
        lines = f"{len(text.splitlines())} satır"
        text += "\n" + text.replace("\0", "")  # the second view finds what UTF-16 text says
        words = set(re.findall(r"\w+", text))
        places = dict.fromkeys((_OURS[_OURS.index(name)], int(line)) for name, line in reversed(_PLACE.findall(text)))
        shown = [f"{name}.py:{line}" for name, line in places][:PLACES_CAP]
        return _capped([*head, lines], (("neden", _causes(text)), ("hata", [name for name in _ERRORS if name in words]),
                                        ("yer", shown)), TAIL_CAP)
    except Exception:  # noqa: BLE001 - the cause of a failed run is no reason to lose its report
        return "; ".join(head)


def _cause(notes, room):
    """The two cause keys in ``room`` bytes of JSON: whole words go from the end of the error text, then all of it, then
    the message. A word is never cut: a part of a word of ours is no word of ours."""
    cause = {key: notes[key] for key in ("ports_error", "error_tail") if notes.get(key)}
    while cause and (over := len(json.dumps(cause, ensure_ascii=True)) - room) > 0:
        tail = cause.pop("error_tail", None)
        if tail is None:
            return {}
        cut = tail[:-(over // 12 + 1)]  # one character is at most 12 bytes of JSON
        tail = cut[:max(cut.rfind("; "), cut.rfind(", "), 0)]
        if tail.startswith(MARKER):
            cause["error_tail"] = tail
    return cause


def _report(path, end, runs, notes=None):
    """One ASCII JSON line of at most REPORT_CAP bytes (the cause drops first, then the oldest waits,
    then the oldest run ids), written whole (temp file then replace); False when it cannot be."""
    try:
        extras = _extras(notes or {})
        waits = list((notes or {}).get("waits", ()))

        def text():
            return json.dumps({"end": end, "runs": runs, **extras, **({"waits": waits} if waits else {})},
                              ensure_ascii=True) + "\n"

        extras.update(_cause(notes or {}, REPORT_CAP - len(text())))  # its two braces are the ", " that joins it
        line = text()
        while len(line) > REPORT_CAP and (waits or runs):
            if waits:
                waits = waits[1:]
            else:
                runs = runs[1:]
            line = text()
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        _put(target, line.encode("ascii"))  # bytes: text mode on Windows turns "\n" into "\r\n", one past the cap
        return True
    except (OSError, ValueError, TypeError):
        return False


def main(argv, *, drive=None, steps=None, inbox=None, snapshot=None, redact=None, git=None, held=None,
         finish=None, answer=None, live=None):
    """0 when the end is "done", 1 for any other end, 2 when argv has no trusted report path.
    The end goes to the report file. Never raises.

    ``inbox`` is the absolute folder of the correction inbox and ``snapshot`` the snapshot file; None
    leaves that part off. ``redact`` and ``git`` are what work_card and work_preview take: without
    ``redact`` every text in the row is hidden, without ``git`` the preview is empty.

    ``held`` is a dict that always has the driver lease of this child, for work_provider.project_drive.

    ``finish(core, run_id, halt=...)`` is work_finish.finish_run with its other arguments bound. It is one
    more step after the last one, called when the run is ACCEPTING or INTEGRATING, and once more when it
    left the run INTEGRATING. The end word then comes from the stored state: "done" for DONE, for a run
    that waits for the operator's acceptance and for a run with slices left; "failed" with the reason for
    NEEDS_INPUT, FAILED and every refusal. ``halt`` renews the driver lease and then reads the stop mark.
    Once ``finish`` has returned, a stop is applied only to a run that is still ACCEPTING: the result
    of an INTEGRATING one may be delivered already. For the same reason a child that finds a stopped run
    INTEGRATING leaves the stop to ``finish``: while a claim is open, ``halt`` does not count the stop, so
    the receipt is looked up first; without ``finish`` it ends "failed" and writes nothing.
    A child that finds the run ACCEPTING or INTEGRATING takes no slice: only ``finish`` is left. When
    ``finish`` is None, such a run stays as it is and the child ends "failed" with the reason "no_finish".
    With ``--finish-only`` (the service going on without his click) every other run ends "not_waiting", and a
    run of which any job was stopped, or whose stop marks cannot be read, ends "stopped"; nothing is written.

    ``answer()`` gives the operator's answer from the accept card, or None while there is none. It is asked,
    and passed to ``finish`` as ``answer=``, only while the run is ACCEPTING.

    ``live`` is the _Live of a real child: it says why a live run did not start or was not done."""
    pairs = _pairs(argv)
    if pairs is None:
        return 2
    notes = {}
    if pairs["--mode"] == "waiting" and _values_ok(pairs):
        return _waiting(pairs)
    try:
        extras = (inbox, snapshot, redact, git, held, finish, answer, notes, live)
        end, runs = _work(pairs, drive, steps, *extras) if _values_ok(pairs) else ("bad_args", [])
    except Exception:  # noqa: BLE001 - the child never raises; the report says how it ended
        end, runs = "failed", []
    if live is not None:
        try:
            end = live.end(end, notes)
            if end == "failed":
                live.cause(notes)
        except Exception:  # noqa: BLE001 - as above, also for a live that is none
            end = "failed"
    if pairs["--mode"] == "run" and "waits" not in notes:  # it ended before it could read the wait
        notes["waits"] = [[pairs["--run"], UNKNOWN_WAIT, 0]]
    _report(pairs["--report"], end, runs, notes)
    return 0 if end == "done" else 1


def _now_after(run):
    now = datetime.now(timezone.utc)
    return max(now, run.updated_at) if run is not None else now


def _why_not_cut(memory, run, marks):
    """None when a restart cut this build, else why it cannot go on. ``marks`` are the operator's stop marks.

    A run he stopped is INTERRUPTED too. His stop leaves a mark under the id of its job, which starts with the
    key of the run, and only the boot sweep writes ``old_boot_id``. A job that was killed while it stopped is
    found by the sweep, so both are asked; what cannot be read counts as a stop."""
    from jarvis.job_sources import run_job_prefix
    from jarvis.work_ledger import RunState

    if run is None or run.state is not RunState.INTERRUPTED or run.resume_state is not RunState.BUILDING:
        return "not a cut build"
    if type(marks) is not set:
        return "the stop marks cannot be read"
    if any(mark.startswith(run_job_prefix(run.run_id)) for mark in marks):
        return "the operator stopped it"
    for event in reversed(memory.work_events(run.run_id)):
        payload = json.loads(event.payload_json)
        if isinstance(payload, dict) and payload.get("to") == RunState.INTERRUPTED.value:
            return None if "old_boot_id" in payload else "no restart cut it"
    return "no restart cut it"


def _first_click(events):
    """The click that the first live start wrote to the run's own record, as it stands there; None without one."""
    return next((p[LIVE_CLICK] for e in events if LIVE_CLICK in (p := json.loads(e.payload_json))), None)


def _plan_facts(brief):
    """The facts a live start sizes its plan by. A mark keeps the size that the intake read before the project folder
    was made. The folder is there from the first start on, and would make a small job medium."""
    from jarvis import work_planner

    return {**work_planner.brief_facts(brief, large_forced=False)[1], "existing_repo": False}


def _approved_brief(state, run_id, bound):
    """The brief of an intake run from ONE read, when it is the one he approved (LIVEBIND1). None for another brief,
    an unreadable one and a run without a bound hash. The comparison is that of the finish (``work_finish``)."""
    from jarvis import work_brief_store as store, work_intake
    from jarvis.clarify import brief_hash

    try:  # the looks of ``store.read_brief_state``, around the one read
        folder = store._home(state) / store.DIR_NAME
        path = folder / f"{_ITEM_RUN.fullmatch(run_id).group(1)}.json"
        if not (store._plain(folder, stat.S_ISDIR) and store._plain(path, stat.S_ISREG)):
            return None
        brief = work_intake._read_brief(path)
        brief = replace(brief, target_location=work_intake._real_target(brief.target_location))
        return brief if brief_hash(brief) == bound["brief_hash"] else None
    except Exception:  # noqa: BLE001 - any doubt is not the approved brief
        return None


def _size_and_brief(state, run_id, bound):
    """(size, ready) of a run from ONE read of its brief (PROJPAUSE1), so the two never speak of different files.

    The size is that of the approved plan as ``_Live._prepare`` reads it (PROJRESUME3). The size in the run's own
    record is not it: only a large run may wait for a card, so that one is always large. ``ready`` is False when the
    brief of an intake run is not there whole or is not the approved one: its live child refuses such a job
    (``_Live._load``), and the size of its plan, and so its time, is not known; it then counts as large, as on the
    card. A run id that is none of an intake has no brief."""
    from jarvis.work_plan import Plan, classify

    if _ITEM_RUN.fullmatch(run_id) is None:
        return "large", True
    brief = _approved_brief(state, run_id, bound)
    if brief is None:
        return "large", False
    return classify(_plan_facts(brief), Plan.from_dict(bound["plan"]))[0], True


def _time_is_up(memory, run_id, size, bound, now):
    """True when the wall time of the approved plan is over since the first click (PROJRESUME3): a cut does not set
    the clock back. A click that cannot be read is no time left. A run without the row counts from its making, as
    in ``_Live._clock``."""
    click = _first_click(memory.work_events(run_id))
    if click is None:
        click = memory.latest_work_run(run_id).created_at.isoformat()
    from jarvis.work_controls import budget_for
    from jarvis.work_live_ports import _moment
    from jarvis.work_plan import Plan

    wall = Plan.from_dict(bound["plan"]).budgets.wall_clock_seconds
    if size != "large":  # as live_budget: the envelope of the size, cut to the plan's cap
        wall = min(wall, budget_for(size, model_calls=0).wall_seconds)
    start = _moment(click)
    return start is None or not 0 <= (now - start).total_seconds() < wall


def _cut(core, pairs, notes):
    """The builds mode "resume" would take now, newest last, with what a trial mark names, and those whose pause or
    end it still owes: these stay in the list past their approval and time, as only from here he can end them. Writes
    nothing but the report. A run that cannot be read is left out; it does not hide the others."""
    from jarvis.job_sources import CUT_CAP, cut_ok

    marks = jr.FileStopMarkStore(Path(pairs["--state"])).load()
    found = []
    for run in core.memory.work_runs_open():
        try:
            pause = _cut_pause(core.memory, run, marks)
            if not pause and _why_not_cut(core.memory, run, marks) is not None:
                continue
            events, steps = core.memory.work_events(run.run_id), core.memory.work_steps(run.run_id)
            now = max([_now_after(run)] + [s.updated_at for s in steps])
            steps = [(_owed_rows(s, events, now) or [s])[-1] for s in steps]
            ends = pause or _spent(steps, events)  # only its end or its pause is owed: that never lapses
            if not ends and core.project_approval_refusal(run.run_id, at=_now_after(run)) is not None:
                continue
            bound, approval = _latest(core, run.run_id, "plan"), _latest(core, run.run_id, "approval")["approval"]
            size, ready = _size_and_brief(pairs["--state"], run.run_id, bound)
            if not ends and (not ready or _time_is_up(core.memory, run.run_id, size, bound, _now_after(run))):
                continue
            one = {"run": run.run_id, "plan_hash": bound["plan_hash"], "size": size}
            if approval["approver"] == "operator" and cut_ok(one):  # run_grant would refuse any other yes
                found.append((run.updated_at, run.run_id, one))
        except Exception:  # noqa: BLE001 - one bad record must not take the question away from the rest
            continue
    notes["cut"] = [one for _at, _run, one in sorted(found, key=lambda f: f[:2])[-CUT_CAP:]]
    return "done", []


def _gone(pid, born):
    """True only when the process ``pid`` that was born at ``born`` is provably dead: no process has the
    number, the one that has it ended, or it was born at another time. Anything untellable is False, also a birth
    that is no Windows file time of the years 1917 to 2234."""
    try:
        if not (type(pid) is str and type(born) is str and re.fullmatch("[1-9][0-9]{0,9}", pid)
                and re.fullmatch("1[0-9]{17}", born) and int(pid) <= 0xFFFFFFFF):
            return False
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes, k32.OpenProcess.restype = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32], \
            ctypes.c_void_p
        k32.WaitForSingleObject.argtypes, k32.WaitForSingleObject.restype = [ctypes.c_void_p, ctypes.c_uint32], \
            ctypes.c_uint32
        k32.GetProcessTimes.argtypes = [ctypes.c_void_p] + [ctypes.POINTER(ctypes.c_uint64)] * 4
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = k32.OpenProcess(0x1000 | 0x00100000, False, int(pid))  # QUERY_LIMITED_INFORMATION, SYNCHRONIZE
        if not handle:
            return ctypes.get_last_error() == 87  # no such process; any other error (access) proves nothing
        try:
            if k32.WaitForSingleObject(handle, 0) == 0:
                return True  # it ended, only a handle keeps the number
            times = [ctypes.c_uint64() for _ in range(4)]
            return bool(k32.GetProcessTimes(handle, *map(ctypes.byref, times))) and times[0].value != int(born)
        finally:
            k32.CloseHandle(handle)
    except Exception:  # no such system call here
        return False


def _put(target, data):
    """Write ``target`` whole or not at all. The new file is made here under a name nobody can foretell, so no
    link that lies there is written through. A failure raises; what it leaves behind never adds a second one."""
    handle, fresh = tempfile.mkstemp(dir=target.parent, prefix=target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(data)
        os.replace(fresh, target)
    except BaseException:
        try:
            os.unlink(fresh)
        except OSError:
            pass
        raise


def _own(path, lease):
    """Say next to the lease which process took it (a run id has no dot: never a lease file). A note that
    cannot be written costs only the proof: the next resume then waits for the end of the lease."""
    from jarvis.card_command import born_of

    pid = os.getpid()
    try:
        _put(path.with_suffix(".owner"), json.dumps({"boot": lease.owner, "epoch": lease.epoch, "pid": str(pid),
                                                     "born": born_of(pid)}).encode("ascii"))
    except (OSError, ValueError):
        pass


def _take_over(path, boot, run_id):
    """The lease of a driver that is provably dead, for the resume; None while that is not proved. Only the
    exact lease the note speaks of is ended, so a lease that somebody took in between stays his."""
    try:
        held = n6_lease.Lease(**{k: v for k, v in json.loads(path.read_text(encoding="utf-8")).items()
                                 if k in ("owner", "slice_id", "epoch", "expires")})
        with open(path.with_suffix(".owner"), "rb") as file:
            note = json.loads(file.read(1024))
        if (note["boot"], note["epoch"], run_id) != (held.owner, held.epoch, held.slice_id) \
                or not _gone(note["pid"], note["born"]):
            return None
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None
    now = time.time()
    return n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, now) if n6_lease.release(path, held, now) else None


def _patient(step, sleep=time.sleep, tries=20):
    """What ``step`` gives, asked again while that is nothing: 19 waits of 0.25 s, so less than 5 s. A killed
    driver needs a moment to die, and a scanner may hold a lease file for one. Every try asks everything anew,
    so a driver that lives keeps its lease through all of them. An error counts as nothing, but not in the last try."""
    for _ in range(tries - 1):
        with contextlib.suppress(OSError):
            if got := step():
                return got
        sleep(0.25)
    return step()


def _resume(core, pairs, notes):
    """PROJRESUME1: put a build that a restart cut back to BUILDING, at its cut slices.

    Slices first, the run last, each in writes of their own: the mark, the step rows, the step event, the
    run. A stop or a ledger error after any of them leaves the run INTERRUPTED and the next resume goes on
    from there: one cut gets one mark (a mark that no step event and no stage row follows is this cut's and
    is not written again), a slice already pending gets only the step event it still lacks, and a run with
    all slices pending is only moved. The stage a cut slice had is not removed here and not used again: by
    the mark the stage port of the run moves it aside and starts a fresh one."""
    from jarvis.work_ledger import (EventKind, RunState, StepState, WorkEvent, WorkLedgerError, advance_step,
                                    event_payload_json)

    run_id, boot, memory = pairs["--run"], pairs["--boot"], core.memory
    if memory.latest_work_run(run_id) is None:
        return "unknown_run", []
    path = Path(pairs["--lease-dir"]) / f"{run_id}.json"
    lease = _patient(lambda: n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, time.time())
                     or _take_over(path, boot, run_id))
    if lease is None:
        return "busy", []  # a driver holds the run, or one of which nobody can say that it is dead
    try:
        _own(path, lease)
        run, marks = memory.latest_work_run(run_id), jr.FileStopMarkStore(Path(pairs["--state"])).load()
        if _half_back(run, memory.work_events(run_id), marks):
            try:  # the second move of an earlier resume, on any boot; a pause needs no approval
                core.advance_project_run(run_id, RunState.PAUSED, boot_id=boot, at=_now_after(run),
                                         extra={BACK_TO_PAUSE: True})
                notes["reason"] = "it waits at a stuck slice"
            except WorkLedgerError:
                notes["reason"] = "the ledger refused the move"
            return "failed", []
        why = _why_not_cut(memory, run, marks)
        if why is not None:
            notes["reason"] = why
            return "failed", []
        steps = memory.work_steps(run_id)
        now = max([_now_after(run)] + [s.updated_at for s in steps])

        def owed(ended):
            for step in steps:
                for row in _owed_rows(step, memory.work_events(run_id), now, ended):
                    memory.append_work_step(row)
            return memory.work_steps(run_id)

        try:  # an acceptance that is on record stands, also when the child died before its row
            steps = owed(False)
        except WorkLedgerError:
            notes["reason"] = "the ledger refused the move"
            return "failed", []
        # Before every other question: a slice whose one more round began and was cut has none left, and core drives
        # no begun slice again. Without this end the run would go on for ever with nothing to do.
        if _spent(steps, memory.work_events(run_id)):
            try:
                owed(True)
                core.advance_project_run(run_id, RunState.FAILED, boot_id=boot, at=now, extra={STUCK_TWICE: True})
                notes["reason"] = "it is stuck for the second time"
            except WorkLedgerError:
                notes["reason"] = "the ledger refused the move"  # it stays interrupted: the next resume ends it
            return "failed", []
        refusal = core.project_approval_refusal(run_id, at=now)
        if refusal is not None:
            notes["reason"] = f"approval refused: {refusal}"
            return "failed", []
        # Before the time and the brief: a paused run needs neither to stand, and only there can he end it.
        if _waits_for_him(steps, memory.work_events(run_id)):
            try:
                # It was paused, not at work: back to the pause, where his tap or his stop finds it. The ledger knows
                # no direct move; what stops between the two is finished by the next resume (``_half_back``).
                for state in (RunState.BUILDING, RunState.PAUSED):
                    core.advance_project_run(run_id, state, boot_id=boot, at=now, extra={BACK_TO_PAUSE: True})
                notes["reason"] = "it waits at a stuck slice"
            except WorkLedgerError:
                notes["reason"] = "the ledger refused the move"
            return "failed", []
        # The size of the trial mark is not read here: the live child is the one gate for it (``_Live._prepare``).
        bound = _latest(core, run_id, "plan")
        size, ready = _size_and_brief(pairs["--state"], run_id, bound)
        if not ready:  # before the time: without the approved brief the size, and so the time, is not known
            notes["reason"] = BRIEF_CHANGED
            return "failed", []
        if _time_is_up(memory, run_id, size, bound, now):
            notes["reason"] = "the time of the job ran out"
            return "failed", []
        try:
            for step in steps:
                events = memory.work_events(run_id)
                # One cut, one mark: an earlier resume that stopped after the mark has written it already.
                marked = lost = False
                for event in reversed(events):
                    payload = json.loads(event.payload_json)
                    if event.step_key != step.key or not isinstance(payload, dict):
                        continue
                    if event.kind == EventKind.STEP_STATE or payload.get("gate") == "stage":
                        # A killed child wrote its events, but no row: the row still says pending.
                        lost = step.state is StepState.PENDING and \
                            payload.get("state", StepState.PENDING.value) != StepState.PENDING.value
                        break  # the slice went on after any older mark: that one was of an earlier cut
                    if event.kind == EventKind.PROGRESS and RESUMED_CUT in payload:
                        marked = True
                        break
                if lost or step.state in (StepState.INTERRUPTED, StepState.RUNNING):
                    if not marked:
                        memory.append_work_event(WorkEvent(
                            run_id, events[-1].seq + 1 if events else 1, EventKind.PROGRESS,
                            now, step.key, event_payload_json({RESUMED_CUT: True})))
                    if step.state is StepState.RUNNING:  # killed before recovery could mark it
                        step = advance_step(step, StepState.INTERRUPTED, at=now)
                        memory.append_work_step(step)
                    if step.state is not StepState.PENDING:
                        step = advance_step(step, StepState.PENDING, at=now)
                        memory.append_work_step(step)
                elif not (marked and step.state is StepState.PENDING):
                    continue  # accepted, pending and waiting slices stay as they are
                # else: an earlier resume stopped between the pending row and its event; only that is owed
                events = memory.work_events(run_id)
                memory.append_work_event(WorkEvent(
                    run_id, events[-1].seq + 1, EventKind.STEP_STATE, now, step.key,
                    event_payload_json({"state": step.state.value, "attempt": step.attempt})))
            core.advance_project_run(run_id, RunState.BUILDING, boot_id=boot, at=now, extra={"resumed": True})
        except WorkLedgerError:
            notes["reason"] = "the ledger refused the move"
            return "failed", []
        return "done", [run_id]
    finally:
        _patient(lambda: n6_lease.release(path, lease, time.time()))  # kept, it would stop the run child


class _Sending:
    """The caller's worker; ``sent`` runs once ``start`` has returned, so never for a task that was not sent."""

    def __init__(self, worker, sent):
        self._worker, self._sent = worker, sent

    def __getattr__(self, name):
        return getattr(self._worker, name)

    def start(self, task):
        started = self._worker.start(task)
        self._sent()
        return started


def _with_corrections(drive, inbox, run_id):
    """``drive`` with the open corrections added to the findings each worker task gets.

    Only the task and worker ports change; grants, gates and budgets stay the caller's. An unreadable
    inbox leaves the task as it was. A failed acknowledgement means the correction is sent again."""
    from jarvis import work_inbox

    def corrected(*args):
        provided = drive(*args)
        if not isinstance(provided, Mapping):
            return provided  # a refusal: core reports it
        task, worker = provided.get("task"), provided.get("worker")
        if not callable(task) or not callable(worker):
            return provided  # core refuses it, as it does without an inbox
        pending = []

        def with_open(step, stage, findings):
            got = work_inbox.read(inbox, run_id)
            pending[:] = got if type(got) is tuple else ()
            return task(step, stage, (*findings, *({"gate": "correction", "detail": c.text} for c in pending)))

        def sent():
            for correction in pending:
                work_inbox.ack(inbox, run_id, correction.id)

        return {**provided, "task": with_open, "worker": lambda *a: _Sending(worker(*a), sent)}
    return corrected


def _checkpoint(events):
    """The ref of the newest passed apply gate in the run's events, or None."""
    for event in reversed(events):
        payload = json.loads(event.payload_json)
        if payload.get("gate") == "apply" and payload.get("passed") is True:
            return payload.get("ref")
    return None


def _payloads(events):
    """(event, its mapping) of each row that holds one. A bad row is skipped, it never stops the pass."""
    for event in events:
        try:
            payload = json.loads(event.payload_json)
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            yield event, payload


def _failed(steps, events):
    """[(slice, its last failed gate row)] of the slices not accepted, by number. The rows that only close a
    try (no written cause, the cap) are not the finding."""
    failed = {}
    for event, payload in _payloads(events):
        if payload.get("passed") is False and type(payload.get("gate")) is str \
                and payload["gate"] not in ("root_cause", "retry_cap", "non_retriable"):
            failed[event.step_key] = payload
    return [(step, failed[step.key]) for step in sorted(steps, key=lambda s: s.ordinal)
            if step.state.value != "accepted" and step.key in failed]


def _finding(payload):
    texts = payload.get("findings")
    texts = [t for t in texts if type(t) is str and t.strip()] if isinstance(texts, list) else []
    return texts[-1] if texts else ""


def _stuck(run, steps, events):
    """PROJPAUSE1: (number, count, gate, finding, slug) of the slice a paused run waits at, or None.

    It is the first slice that is not accepted and whose gates failed. Its state does not name it: a first
    failed try leaves it at the gate, a second one after the cap, and the slices that wait for it have no
    failed gate at all. A run that ended because its one more round stuck too says the same (PROJPAUSE2)."""
    if run is None or not (run.state.value == "paused" or run.state.value == "failed"
                           and any(p.get(STUCK_TWICE) is True for _, p in _payloads(events))):
        return None
    for step, payload in _failed(steps, events)[:1]:
        return step.ordinal, len(steps), payload["gate"], _finding(payload), step.slug
    return None


def _stop(core, pairs, notes):
    """PROJPAUSE1, "durdur": end a run that waits paused, also one whose pause a restart cut (its approval may be over, and
    then nothing puts it back to PAUSED). Any other state is refused and stays as it is."""
    from jarvis.work_ledger import RunState, WorkLedgerError

    run_id, boot, memory = pairs["--run"], pairs["--boot"], core.memory
    if memory.latest_work_run(run_id) is None:
        return "unknown_run", []
    path = Path(pairs["--lease-dir"]) / f"{run_id}.json"
    lease = n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, time.time()) or _take_over(path, boot, run_id)
    if lease is None:
        return "busy", []
    try:
        _own(path, lease)
        run = memory.latest_work_run(run_id)  # under the lease: nobody moves it now
        if run.state is not RunState.PAUSED and not _cut_pause(
                memory, run, jr.FileStopMarkStore(Path(pairs["--state"])).load()):
            notes["reason"] = "the run is not paused"
            return "failed", []
        core.advance_project_run(run_id, RunState.CANCELLED, boot_id=boot, at=_now_after(run),
                                 extra={"stopped": True})
        return "done", [run_id]
    except WorkLedgerError:
        notes["reason"] = "the ledger refused the move"
        return "failed", []
    finally:
        n6_lease.release(path, lease, time.time())


def _cut_pause(memory, run, marks):
    """True for a run that a restart, or a resume that did not get to its end, took out of its pause."""
    events = memory.work_events(run.run_id)
    return _half_back(run, events, marks) or (_why_not_cut(memory, run, marks) is None
                                              and _waits_for_him(memory.work_steps(run.run_id), events))


def _worked(events):
    """(event, its mapping, the slice this row proves a writer worked on or None). The state "running" alone is no
    proof: the driver writes it before it asks for the writer. The row of the writer's call, a gate row of the begun
    slice or a state row that follows a try is one."""
    from jarvis.work_ledger import EventKind

    begun = None
    for event, payload in _payloads(events):
        proved, gate = None, payload.get("gate")
        if "to" in payload:
            begun = None  # the run moved: whatever had begun was cut
        elif event.kind == EventKind.STEP_STATE:
            if payload.get("state") == "running":
                begun = event.step_key
            elif payload.get("state") != "pending":  # a resume writes that one, whether or not a writer had begun
                proved = event.step_key
        elif event.kind == EventKind.PROGRESS and gate == "model_call":
            proved = begun if payload.get("who") == "writer" else None
        elif event.kind == EventKind.PROGRESS and gate not in (None, "stage") and event.step_key == begun:
            proved = begun
        yield event, payload, proved


def _round(events, key):
    """(marker, live) of his one more round for this slice; it is live until a writer worked on the slice again."""
    marker, live = None, False
    for _, payload, proved in _worked(events):
        got = payload.get(ONE_MORE)
        if isinstance(got, dict) and got.get("step") == key:
            marker, live = got, True
        elif proved == key:
            live = False
    return marker, live


def _spent(steps, events):
    """True when his one more round of a slice began and the slice is not accepted: it gets no other."""
    rounds = [_round(events, step.key) for step in steps if step.state.value != "accepted"]
    return any(marker is not None and not live for marker, live in rounds)


def _owed_rows(step, events, now, ended=False):
    """The step rows that a killed child still owed for this slice, oldest first; the driver writes the event of a
    state before core writes its row. Only an acceptance is owed while the run goes on: any other cut state is done
    again. With ``ended`` (the run is over) every state is owed, and a cut try is INTERRUPTED, so that it counts as a
    session. No legal way from the row to that state: nothing is owed."""
    from jarvis.work_ledger import EventKind, StepState, WorkLedgerError, advance_step

    said = next((payload for event, payload in reversed(list(_payloads(events)))
                 if event.kind == EventKind.STEP_STATE and event.step_key == step.key), {})
    try:
        to, attempt = StepState(said.get("state")), said.get("attempt")
    except ValueError:
        return []
    if type(attempt) is not int or not (to is StepState.ACCEPTED or ended):
        return []
    to, rows = StepState.INTERRUPTED if to is StepState.RUNNING else to, []
    try:
        while (step.state, step.attempt) != (to, attempt):
            last = step.attempt == attempt
            if step.attempt > attempt or step.state is StepState.ACCEPTED:
                return []
            if step.state is StepState.RUNNING:
                leaves = (StepState.BLOCKED_BY_GATE, StepState.TIMEOUT, StepState.INTERRUPTED)
                state = to if last and to in leaves else StepState.ACCEPTING
            elif step.state is StepState.ACCEPTING and last and to is StepState.ACCEPTED:
                state = to
            else:
                state = StepState.PENDING if step.state is StepState.INTERRUPTED else StepState.RUNNING
            step = advance_step(step, state, at=now)
            rows.append(step)
    except WorkLedgerError:
        return []
    return rows


def _half_back(run, events, marks):
    """True for a run that a resume was putting back to its pause when it was killed or refused between the two moves:
    it stands in BUILDING and nothing is at work. Asked under the lease of the run, or only to list it."""
    from jarvis.job_sources import run_job_prefix
    from jarvis.work_ledger import RunState

    if run is None or run.state is not RunState.BUILDING or type(marks) is not set \
            or any(mark.startswith(run_job_prefix(run.run_id)) for mark in marks):
        return False
    last = next((payload for _, payload in reversed(list(_payloads(events))) if "to" in payload), {})
    return last.get("to") == RunState.BUILDING.value and last.get(BACK_TO_PAUSE) is True


def _waits_for_him(steps, events):
    """True when a slice that failed its gates waits for his word and no slice was cut at work: core has nothing to
    drive, so a run put back to BUILDING would stay there for ever."""
    from jarvis import work_driver
    from jarvis.work_ledger import StepState

    if any(step.state in (StepState.RUNNING, StepState.INTERRUPTED) for step in steps):
        return False
    # A slice that ended without its work (a gate that broke, the last try) waits too: only a stop is left for it.
    ended = (StepState.CANCELLED, StepState.FAILED_AFTER_CAP)
    return any(_round(events, step.key)[0] is None and (step.state in ended or step.state in work_driver._REVISABLE
               and any(r.get("passed") is False for r in _gate_rows(events, step.key))) for step in steps)


def _gate_rows(events, key, worked=False):
    """The gate rows of the slice's current try, for the port ``gate_findings`` of work_driver. With ``worked`` a try
    counts only once a writer worked in it: a try cut before that leaves the findings of the one before."""
    from jarvis.work_ledger import EventKind

    rows, fresh = [], False
    for event, payload, proved in _worked(events):
        if event.step_key == key and event.kind == EventKind.STEP_STATE and payload.get("state") == "running":
            fresh = True
        if fresh and (not worked or proved == key):
            rows, fresh = [], False
        if event.step_key == key and event.kind == EventKind.PROGRESS and "gate" in payload:
            rows.append(payload)
    return rows


def _with_round(core, drive, run_id):
    """``drive`` that also hands over the two ports of his one more round, for that slice and that try only."""
    def again(*args):
        provided, step = drive(*args), args[1]
        if not isinstance(provided, Mapping):
            return provided  # a refusal: core reports it
        events = core.memory.work_events(run_id)
        marker, live = _round(events, step.key)
        if not live or marker.get("attempt") != step.attempt:
            return provided
        rows, asked = _gate_rows(events, step.key, worked=True), (step.key, step.attempt)
        return {**provided, "gate_findings": lambda s: rows,
                "root_cause": lambda s: marker.get("cause") if (s.key, s.attempt) == asked else None}
    return again


def _slice_task(memory, run_id, ordinal):
    """(session id, task) of the one task of the slice, still to do or failed; None when it is not exactly that."""
    from jarvis.core import TaskStatus
    from jarvis.work_provider import _RUN_TASKS

    with memory._connection() as connection:
        rows = connection.execute(_RUN_TASKS, (run_id,)).fetchall()
    found = []
    for task_id, session_id in rows:
        task = memory.load_task(task_id)
        number = task.preferences.get("project_step") if task is not None else None
        if type(number) is int and number == ordinal and task.capability == "project_slice":
            found.append((session_id, task))
    if len(found) != 1 or found[0][1].status not in (TaskStatus.PENDING, TaskStatus.FAILED):
        return None
    return found[0]


def _reopen(memory, run_id, ordinal, path, lease):
    """Put the one failed task of the slice back to pending: core never drives a task that ended. Only the run child
    asks it, for a round that is written and not begun, so a kill between the two leaves it to the next child. The
    save is fenced: a child that lost its lease must not open a task another one finished."""
    from jarvis.core import TaskStatus

    found = _slice_task(memory, run_id, ordinal)
    if found is None:
        return False
    session_id, task = found
    if task.status is TaskStatus.FAILED:
        return n6_lease.fenced(path, lease, time.time(), lambda: memory.save_task(
            session_id, replace(task, status=TaskStatus.PENDING, result_snapshot=None)))
    return True


def _open_at_pause(events):
    """The ids of his sentences that were open when the run paused, or None when nothing says so."""
    noted = None
    for _, payload in _payloads(events):
        if payload.get("to") == "building" and payload.get(BACK_TO_PAUSE) is not True:
            noted = None  # the run was at work again: that was of an earlier pause
        elif OPEN_AT_PAUSE in payload:
            ids = payload[OPEN_AT_PAUSE]
            noted = ids if type(ids) is list and all(type(i) is str for i in ids) else None
    return noted


def _why_not_again(core, pairs, run):
    """(why there is no more round, None, None), or (None, the marker, the moment). Asked under the lease."""
    from jarvis import work_driver, work_inbox
    from jarvis.job_sources import run_job_prefix
    from jarvis.work_controls import budget_for
    from jarvis.work_ledger import RunState
    from jarvis.work_live_ports import run_sessions
    from jarvis.work_plan import Plan
    from jarvis.work_regress import RETRY_CAP, root_cause_ok

    def no(word):
        return word, None, None

    memory, run_id = core.memory, run.run_id
    if run.state is not RunState.PAUSED or run.resume_state is not RunState.BUILDING:
        return no("the run is not paused")
    marks = jr.FileStopMarkStore(Path(pairs["--state"])).load()
    if type(marks) is not set:
        return no("the stop marks cannot be read")
    if any(mark.startswith(run_job_prefix(run_id)) for mark in marks):
        return no("the operator stopped it")
    steps, events = memory.work_steps(run_id), memory.work_events(run_id)
    failed = _failed(steps, events)
    if len(failed) != 1:
        return no("not one stuck slice")
    step, payload = failed[0]
    marker, _ = _round(events, step.key)
    if marker is not None and marker.get("attempt") == step.attempt:
        return no("it was tried again already")
    if marker is not None or step.attempt >= RETRY_CAP:
        return no("it is stuck for the second time")
    rows = _gate_rows(events, step.key)
    found = work_driver._ledger_findings(step, SimpleNamespace(gate_findings=lambda s: rows))
    if not found:
        return no("the finding cannot be read")
    if step.state not in work_driver._REVISABLE or work_driver._fatal(found) \
            or any(f.get("n6_hold") == "yes" for f in found):
        return no("the slice cannot be tried again")
    now = max([_now_after(run)] + [s.updated_at for s in steps])
    refusal = core.project_approval_refusal(run_id, at=now)
    if refusal is not None:
        return no(f"approval refused: {refusal}")
    bound = _latest(core, run_id, "plan")
    size, ready = _size_and_brief(pairs["--state"], run_id, bound)
    if not ready:  # before the time, as in ``_resume``; the word is the one the host has a text for
        return no("the brief is not ready")
    if _time_is_up(memory, run_id, size, bound, now):
        return no("the time of the job ran out")
    caps, used = Plan.from_dict(bound["plan"]).budgets, run_usage(pairs["--db"], run_id)
    sessions = caps.worker_sessions if size == "large" \
        else min(caps.worker_sessions, budget_for(size, model_calls=0).sessions)
    count = run_sessions(used, events)  # writers and reviews, as the stop counts them before the next session
    if count is None or count >= sessions or max(used.model_calls, count) >= caps.model_calls:
        return no("the budget is spent")
    said = work_inbox.read(Path(pairs["--state"]) / "work_runs", run_id)
    if type(said) is not tuple:
        return no("the inbox cannot be read")
    # Only a sentence of this pause is its cause. An older one is still open and reaches the next writer as it is.
    old = _open_at_pause(events)
    new = [c for c in said if c.id not in old] if old is not None else []
    sentence = " ".join(new[-1].text.split()) if new else ""
    failure = f"{step.key}:{step.attempt}"
    cause = f"ROOT CAUSE {failure}: {sentence or HIS_WORD + ' '.join(_finding(payload).split())}"
    error = " ".join([f["detail"] for f in found] + [f.get("message", "") for f in found])  # as work_driver asks it
    if not root_cause_ok(cause, failure, error):
        return no("the sentence says nothing new")
    if _slice_task(memory, run_id, step.ordinal) is None:
        return no("the slice cannot be tried again")
    return None, {"step": step.key, "attempt": step.attempt, "cause": cause}, now


def _again(core, pairs, notes):
    """PROJPAUSE2, "bir daha dene": one more round for the stuck slice. The marker and the move to BUILDING are one
    write, so of two taps one wins, and a kill after it costs at most this one round."""
    from jarvis.work_ledger import RunState, WorkLedgerError

    run_id, boot, memory = pairs["--run"], pairs["--boot"], core.memory
    if memory.latest_work_run(run_id) is None:
        return "unknown_run", []
    path = Path(pairs["--lease-dir"]) / f"{run_id}.json"
    lease = n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, time.time()) or _take_over(path, boot, run_id)
    if lease is None:
        return "busy", []
    try:
        _own(path, lease)
        why, marker, now = _why_not_again(core, pairs, memory.latest_work_run(run_id))
        if why in ("it was tried again already", "it is stuck for the second time"):
            refused = _stuck_twice(core, run_id, boot)  # owed when the ledger refused the end of that round
            if refused:
                why = "the ledger refused the move"
            elif memory.latest_work_run(run_id).state is RunState.FAILED:
                why = "it is stuck for the second time"
        if why is not None:
            notes["reason"] = why
            return "failed", []
        core.advance_project_run(run_id, RunState.BUILDING, boot_id=boot, at=now,
                                 extra={"resumed": True, ONE_MORE: marker})
        return "done", [run_id]
    except WorkLedgerError:
        notes["reason"] = "the ledger refused the move"
        return "failed", []
    finally:
        n6_lease.release(path, lease, time.time())


def _stuck_twice(core, run_id, boot):
    """End a paused run whose one more round was used and whose slice failed a gate again. Nobody asks him twice.
    True only when the ledger refused that end: the run stays paused and the next tap asks for it again."""
    from jarvis.work_ledger import RunState, WorkLedgerError

    memory = core.memory
    run, events = memory.latest_work_run(run_id), memory.work_events(run_id)
    if run is None or run.state is not RunState.PAUSED or run.resume_state is not RunState.BUILDING:
        return False
    for step, _ in _failed(memory.work_steps(run_id), events):
        marker, live = _round(events, step.key)
        if marker is None or live or not any(r.get("passed") is False for r in _gate_rows(events, step.key)):
            continue
        try:
            core.advance_project_run(run_id, RunState.FAILED, boot_id=boot, at=_now_after(run),
                                     extra={STUCK_TWICE: True})
        except WorkLedgerError:
            return True
        return False
    return False


def _paused(core, pairs):
    """After a step that raised: the end of a second stuck round, or which of his sentences were open when the run
    paused. Nothing here hides the error of the step."""
    from jarvis import work_inbox
    from jarvis.work_ledger import EventKind, RunState, WorkEvent, WorkLedgerError, event_payload_json

    memory, run_id = core.memory, pairs["--run"]
    try:
        _stuck_twice(core, run_id, pairs["--boot"])
        run = memory.latest_work_run(run_id)
        if run is None or run.state is not RunState.PAUSED or run.resume_state is not RunState.BUILDING:
            return
        said, events = work_inbox.read(Path(pairs["--state"]) / "work_runs", run_id), memory.work_events(run_id)
        if type(said) is not tuple or _open_at_pause(events) is not None:
            return  # without the note a tap takes the finding as the cause; a first note is not written over
        memory.append_work_event(WorkEvent(run_id, events[-1].seq + 1, EventKind.PROGRESS, _now_after(run), None,
                                           event_payload_json({OPEN_AT_PAUSE: [c.id for c in said]})))
    except (WorkLedgerError, sqlite3.Error, OSError, ValueError):
        pass


def _row(memory, run_id, job_id, redact, git):
    """The run's row now, with the preview of its newest checkpoint, or work_card's refusal.
    The row of a paused run names the slice it is stuck at, the gate and the finding."""
    from jarvis import work_card, work_preview

    got = work_preview.build_preview(_checkpoint(memory.work_events(run_id)), git, redact)
    preview = got.text if type(got) is work_preview.Preview else ""  # refused, or no checkpoint yet
    run = memory.latest_work_run(run_id)  # after git, which may take long: the row says it is true now
    steps, blocked = memory.work_steps(run_id), ""
    stuck = _stuck(run, steps, memory.work_events(run_id))
    if stuck is not None:
        part, parts, gate, finding, slug = stuck
        said = "takıldı" if run.state.value == "paused" else "ikinci kez takıldı, iş durdu"
        blocked = f"{slug} {said} ({work_card.stuck_words(part, parts, gate)})" + (f": {finding}" if finding else "")
    return work_card.build_row(run, steps, job_id=job_id, at=_now_after(run),
                               redact=redact, blocked=blocked, preview=preview)


def _child_store(db):
    """The store this child writes the ledger with: it waits longer for a slow disk than the window does."""
    from jarvis.memory import SQLiteMemoryStore, for_job_child

    return for_job_child(SQLiteMemoryStore(db))


def _work(pairs, drive, steps, inbox=None, snapshot=None, redact=None, git=None, held=None, finish=None,
          answer=None, notes=None, live=None):
    notes = {} if notes is None else notes  # what the report says besides the end word
    db = Path(pairs["--db"])
    if not db.is_file():
        return "no_db", []  # never create a ledger
    if pairs["--mode"] == "run" and (not callable(drive) or not callable(steps)
                                     or not (finish is None or callable(finish))
                                     or not (answer is None or callable(answer))):
        return "no_drive", []  # before the store opens; only __main__ brings the production pair
    if live is not None and live.on and pairs["--mode"] == "run" and finish is None:
        notes["reason"] = "live: no_finish"  # ports alone would write a program that nobody gets
        return "failed", []
    from jarvis.core import AgentCore
    from jarvis.registry import ToolRegistry
    from jarvis.work_ledger import EventKind, RunState, WorkLedgerError, advance_run

    core = AgentCore(ToolRegistry(), _child_store(db))
    boot = pairs["--boot"]
    if pairs["--mode"] == "recover":
        runs = core.recover_project_runs(boot, now=datetime.now(timezone.utc))
        runs = [r for r in runs if type(r) is str and _RUN_ID.fullmatch(r)][-RUNS_CAP:]
        notes["waits"] = _recovered_waits(core.memory, runs)
        return "done", runs
    if pairs["--mode"] == "resume":
        return _resume(core, pairs, notes)
    if pairs["--mode"] == "cut":
        return _cut(core, pairs, notes)
    if pairs["--mode"] == "stop":
        return _stop(core, pairs, notes)
    if pairs["--mode"] == "again":
        return _again(core, pairs, notes)
    run_id, job_id = pairs["--run"], pairs["--job"]
    if core.memory.latest_work_run(run_id) is None:
        return "unknown_run", []
    path = Path(pairs["--lease-dir"]) / f"{run_id}.json"
    lease = _patient(lambda: n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, time.time()))
    if lease is None:
        return "busy", []  # another driver holds this run (or held it and died before its TTL)
    _own(path, lease)
    if held is not None:
        # Once is enough: a renewal keeps the epoch, and the lease file has the newest expiry.
        held.update(lease_dir=path.parent, held_lease=lease)
    stops = jr.FileStopMarkStore(Path(pairs["--state"]))
    only = "--finish-only" in pairs

    def door():
        """The end word of a run that the host may not go on with by itself, else None. Read fresh, under the lease:
        what the host believed when it started this child counts for nothing."""
        marks, run = stops.load(), core.memory.latest_work_run(run_id)
        if not _not_stopped(run_id, marks):
            return "stopped"  # any job of this run has his stop, or the marks cannot be read
        if run is None:
            return "unknown_run"  # gone since this child asked for it
        return None if run.state.value in _LAST or _swept(core.memory, run, marks) else "not_waiting"

    def claimed(events):
        """True while a delivery is claimed and nothing says that it did not happen."""
        from jarvis.work_finish import _claims

        claims, undone = _claims([json.loads(event.payload_json) for event in events])
        return claims > undone

    def stopped(asked=False):
        """The end when the run must not step on, else None. ``asked``: by the finish step, for which
        a stop on an INTEGRATING run is WAITS only while a claim is open: its receipt is looked up first. For
        anyone else it is always WAITS ("failed" when the child has no finish step)."""
        marks = stops.load()
        if type(marks) is not set:
            return "failed"  # an unreadable stop file: fail closed, never step blind
        hit = job_id in marks or only and not _not_stopped(run_id, marks)
        events = core.memory.work_events(run_id) if hit else []  # before the run: never newer than it
        run = core.memory.latest_work_run(run_id)
        if run is None or run.state is RunState.INTERRUPTED:
            return "interrupted"  # a newer boot's recovery took the run: stop driving it
        if hit:
            if run.state is RunState.INTEGRATING and (not asked or claimed(events)):
                if finish is not None:
                    return WAITS
                notes["reason"] = "stopped while integrating: the result may be delivered already"
                return "failed"
            moved = advance_run(run, RunState.INTERRUPTED, at=_now_after(run))
            payload = {"from": run.state.value, "to": moved.state.value, "boot_id": boot}
            try:
                wrote = n6_lease.fenced(path, lease, time.time(), lambda: core.memory.append_work_run_at(
                    moved, version=events[-1].seq if events else 0, event_kind=EventKind.INTERRUPTED,
                    event_payload=payload))
            except WorkLedgerError:  # a newer version: someone else moved the run, the next child reads the mark
                wrote = False
            return "interrupted" if wrote else "busy"
        return None

    def before(step):
        """``stopped()`` for the loop: a stop that waits for the finish step does not keep that step away."""
        end = stopped()
        return None if end == WAITS and step is finishing else end

    def snap():
        """Write the snapshot while this child still holds the run. A failure never reaches the run.
        True when a row was built, also when the lease was gone by then and nothing was written."""
        if snapshot is None:
            return False
        row = None
        try:
            from jarvis import work_card

            row = _row(core.memory, run_id, job_id, redact, git)  # git runs before the lease lock is taken
            n6_lease.fenced(path, lease, time.time(), lambda: work_card.write_snapshot(snapshot, run_id, row))
        except Exception:  # noqa: BLE001 - only the view is lost; the old file stays and grows stale
            pass
        return type(row) is dict

    heard = []  # the last answer of the finish step; empty: none came, so nobody knows if a check is his

    def wait():
        """Put the wait of this run into the report. A state that cannot be read is told as "unknown"."""
        try:
            now, events = state().value, core.memory.work_events(run_id)
            got = _wait(run_id, now, events, bool(heard and heard[0].waiting))
            if now == "accepting" and not heard and _before_the_crash(events)[1]:  # he had been asked
                got = [run_id, UNKNOWN_WAIT, 0]
        except Exception:  # noqa: BLE001 - the end word is known; only the wait is not
            got = [run_id, UNKNOWN_WAIT, 0]
        notes["waits"] = [] if got is None else [got]

    halted = []  # the end word once the finish step was told to stop: every later question gets it too

    def renewed(seconds=0.0):
        """True when the lease holds for ``seconds`` past its TTL; else the finish step ends "busy"."""
        nonlocal lease
        got = n6_lease.renew(path, lease, DRIVER_TTL_S + seconds, time.time())
        if got is None:  # taken, or its lock was held: the old one is kept for the release
            halted.append("busy")
            return False
        lease = got
        return True

    def halt(seconds=0.0):
        """None when the finish step may go on; the lease is then renewed for ``seconds`` past its TTL."""
        if not halted and renewed(seconds):  # the lease first: without it the stop is not ours to write
            end = stopped(asked=True)
            if end not in (None, WAITS):
                halted.append(end)
        return halted[0] if halted else None

    def state():
        return core.memory.latest_work_run(run_id).state

    def finishing():
        """The last step: finish the run when every slice is accepted; the end word by its stored state."""
        from jarvis.work_finish import Finished, LostRefusal
        from jarvis.work_plan import Refusal

        got, now = None, state()
        called = now in (RunState.ACCEPTING, RunState.INTEGRATING)
        if called:
            for last in (False, True):  # bounded: a delivery that is refused again waits for the next child
                try:
                    told = {"answer": answer()} if answer is not None and now is RunState.ACCEPTING else {}
                    if type(told.get("answer")) is Refusal:
                        got = told["answer"]  # what he said cannot be read: that is not "nobody answered"
                        break
                    got = finish(core, run_id, halt=halt, **told)
                except Exception as exc:  # noqa: BLE001 - the stored state still decides
                    got = Refusal("unavailable", f"the finish step stopped: {type(exc).__name__}")
                if type(got) in (Finished, LostRefusal) and type(got.lost) is int and got.lost > 0:
                    notes["lost_notices"] = notes.get("lost_notices", 0) + got.lost
                heard[:] = [got] if type(got) is Finished else []
                now = state()
                # The renewal is for the next call only and asks no stop: a claim may be open.
                if last or now is not RunState.INTEGRATING or halted or not renewed():
                    break
        if now is RunState.DONE:
            return "done"
        reason = (got.reason if type(got) is Finished
                  else f"{got.code}: {got.detail}" if type(got) in (Refusal, LostRefusal)
                  else "finish gave no result" if called else "")
        if now not in (RunState.NEEDS_INPUT, RunState.FAILED):
            if not called:
                return "done"  # slices remain, or the run waits for something else
            # The one rule for a stop once finish has returned: only an ACCEPTING run has surely delivered
            # nothing. In INTEGRATING a claim may be open, so the mark waits and the run goes to the next child.
            end = (halted[0] if halted else "interrupted" if now is RunState.INTERRUPTED
                   else before(finishing) if now is RunState.ACCEPTING else None)
            if end is not None:
                if end == "failed":
                    notes["reason"] = "the stop marks cannot be read"
                return end
            if type(got) is Finished and now is RunState.ACCEPTING:
                notes["waiting"] = sorted(item.number for item in got.waiting)  # numbers only, never a text
                return "done"  # it waits for the operator's acceptance
        notes["reason"] = reason or f"the run is {now.value}"
        return "failed"

    def resumed():
        """A start of the service took a run that only waited for his acceptance, or for its delivery: it goes
        back to there. A run that he stopped himself has no old boot in its stop and stays stopped."""
        run = core.memory.latest_work_run(run_id)
        if finish is None or not _swept(core.memory, run, stops.load()):
            return
        n6_lease.fenced(path, lease, time.time(), lambda: core.advance_project_run(
            run_id, run.resume_state, boot_id=boot, at=_now_after(run)))

    try:
        end = door() if only else None
        if end is not None:
            snapshot = None  # it writes nothing at all
            return end, []
        if live is not None and live.on and live.other_brief(run_id):
            snapshot = None  # it writes nothing at all
            notes["reason"] = f"live: {BRIEF_CHANGED}"
            return "failed", []
        resumed()
        end = stopped()  # also before the first step: an empty steps list never ends "done" unchecked
        if end not in (None, WAITS):
            return end, []
        if not only and any(s.state.value not in ("pending", "accepted") for s in core.memory.work_steps(run_id)) and any(
                ONE_MORE in payload for _, payload in _payloads(core.memory.work_events(run_id))):
            events = core.memory.work_events(run_id)
            for slice_ in core.memory.work_steps(run_id):
                marker, live_round = _round(events, slice_.key)
                if live_round and marker.get("attempt") == slice_.attempt:
                    _reopen(core.memory, run_id, slice_.ordinal, path, lease)  # a task in any other state is left to core
            drive = _with_round(core, drive, run_id)  # a begun slice has a marker; under the lease none is written now
        core.project_drive = drive if inbox is None else _with_corrections(drive, inbox, run_id)
        # Past the slices: core refuses each of them, also one whose child died before its task was saved.
        slices = () if only or state() in (RunState.ACCEPTING, RunState.INTEGRATING) else steps(core, run_id)
        if type(slices) is jr.Refused:
            notes["reason"] = slices.reason
            return "failed", []
        for step in itertools.chain(slices, () if finish is None else (finishing,)):
            end = before(step)
            if end == WAITS:
                continue  # no slice of a stopped run is taken
            if end is not None:
                return end, []
            lease = n6_lease.renew(path, lease, DRIVER_TTL_S, time.time())
            if lease is None:
                return "busy", []
            if snap():
                # both again: git may take long to build the preview, so the lease may be another driver's now
                lease = n6_lease.renew(path, lease, DRIVER_TTL_S, time.time())
                if lease is None:
                    return "busy", []
            end = before(step)
            if end == WAITS:
                continue
            if end is not None:
                return end, []
            try:
                end = step()
            except Exception:
                # A stop that reached the live worker ends its slice as not accepted: then the stop is the end word.
                # Only the mark says so: a run that the core left interrupted by a refusal was not stopped by anyone.
                marks = stops.load() if live is not None and live.on else None
                if type(marks) is not set or job_id not in marks:
                    _paused(core, pairs)
                    raise
                end = stopped()
                if end in (None, WAITS):
                    _paused(core, pairs)
                    raise
                return end, []
            if step is finishing:
                return end, []
        if state() in (RunState.ACCEPTING, RunState.INTEGRATING):  # only without a finish step: nothing was delivered
            notes["reason"] = "no_finish"
            return "failed", []
        return "done", []
    finally:
        try:
            if live is not None:
                live.release()
        finally:  # a live value without a working release keeps no lease: main says "failed"
            if lease is not None:
                snap()
                wait()
                n6_lease.release(path, lease, time.time())


def _latest(core, run_id, key):
    """The newest payload of the run that has ``key``; StopIteration when there is none."""
    return next(p for e in reversed(core.memory.work_events(run_id)) if key in (p := json.loads(e.payload_json)))


# Every git command work_preview asks for, and how many object names follow it. stage_git also allows commands that write.
_READS = {("rev-parse",): 1, ("rev-parse", "--verify"): 1, ("ls-tree", "-r", "-z", "--full-tree"): 1,
          ("diff-tree", "--raw", "-z", "--no-abbrev", "-r", "--no-renames"): 2,
          ("diff-tree", "-p", "-r", "--no-renames"): 2, ("cat-file", "-s"): 1, ("cat-file", "blob"): 1}


def _job_git(db, run_id):
    """git(*args) for the preview of this run: the forms of _READS, in the project folder that its ledger names.

    The folder is read at the first call and must be its own real path at every call, so a link never leads out
    of it. stage_git keeps the PC's own config, hooks, pager and credentials away. Raises for anything else."""
    known = []

    def git(*args):
        from jarvis import stage_git
        from jarvis.memory import SQLiteMemoryStore
        from jarvis.work_intake import _real_target

        if not any(args[:len(form)] == form and len(args) == len(form) + names
                   and not any(str(name).startswith("-") for name in args[len(form):])
                   for form, names in _READS.items()):
            raise ValueError("the preview only reads")
        if not known:
            if not Path(db).is_file():  # the store would make a new file
                raise ValueError("no ledger")
            known.append(_latest(SimpleNamespace(memory=SQLiteMemoryStore(Path(db))), run_id, "plan")["project_root"])
        root = known[0]
        if type(root) is not str or _real_target(root) != root:
            raise ValueError("not the folder of the job")
        return stage_git.run(root, *args)
    return git


def run_grant(db, run_id, now):
    """The targets the operator approved for this run, read from its own ledger record; () for anything else.

    core compares a grant with the targets of the plan, and those are names inside the project folder, never
    the folder itself. So the grant is exactly those names, and only while: the run is BUILDING, its approval
    is valid at ``now`` and is the operator's for this very plan hash, the stored plan still has that hash,
    and its project folder is one real local path. Never raises."""
    try:
        from jarvis.core import AgentCore, _plan_targets
        from jarvis.memory import SQLiteMemoryStore
        from jarvis.registry import ToolRegistry
        from jarvis.work_intake import _real_target
        from jarvis.work_ledger import RunState
        from jarvis.work_plan import Plan, known_size, validate

        if not Path(db).is_file():  # the store would make a new file
            return ()
        core = AgentCore(ToolRegistry(), SQLiteMemoryStore(Path(db)))
        if core.memory.latest_work_run(run_id).state is not RunState.BUILDING:
            return ()
        if core.project_approval_refusal(run_id, at=now) is not None:
            return ()
        bound, approval = _latest(core, run_id, "plan"), _latest(core, run_id, "approval")["approval"]
        plan, root = Plan.from_dict(bound["plan"]), bound["project_root"]
        if approval["approver"] != "operator":  # core also takes a read-back for a small run
            return ()
        if not plan.plan_hash == bound["plan_hash"] == approval["plan_hash"]:
            return ()
        if type(root) is not str or _real_target(root) != root:
            return ()
        # a target outside the run's own folder, or more than the size he approved may hold
        if validate(plan, root, jarvis_repo=bound["jarvis_repo"], size=known_size(bound.get("size"))):
            return ()
        return _plan_targets(plan)
    except Exception:  # noqa: BLE001 - an unreadable record grants nothing
        return ()


def quota_known(status, ledger, now):
    """True only when both usage files give a known quota that the queue would start a run on."""
    try:
        from jarvis import work_supervisor, work_usage

        return type(work_supervisor.e6_gate(work_usage.read_usage(status, ledger, now=now), now)) is work_supervisor.E6State
    except Exception:  # noqa: BLE001 - unknown is not available
        return False


def run_usage(db, run_id):
    """What the ledger knows the run has used: one session for each attempt of a slice that has started.
    None when it cannot be read, and core refuses an unknown usage."""
    from jarvis.memory import SQLiteMemoryStore
    from jarvis.work_controls import Usage
    from jarvis.work_ledger import StepState
    from jarvis.work_ports import cut_sessions, model_calls

    # VXBUDGET1: the model calls are the rows that the ports wrote to the run's own record before each call.
    try:
        store = SQLiteMemoryStore(Path(db))
        steps, calls = store.work_steps(run_id), model_calls(store, run_id)
        # PROJRESUME1: a slice put back to pending after a cut had used a session; its marker keeps it counted.
        # PROJRESUME3: a child that was killed wrote no row of its sessions; their events count then.
        sessions = sum(s.attempt - (s.state is StepState.PENDING) for s in steps)
        events = store.work_events(run_id)
        for step in steps if any(RESUMED_CUT in event.payload_json for event in events) else ():
            own, (cut, begun) = step.attempt - (step.state is StepState.PENDING), cut_sessions(events, step.key)
            sessions += max(cut, begun - own)
        return Usage(sessions=sessions, model_calls=calls)  # type: ignore[arg-type]  # a count of None is refused by Usage itself
    except Exception:  # noqa: BLE001 - a record that cannot be read counts as budget spent: core refuses None
        return None


def budget_misfit(plan, budget):
    """The plain sentence of a ``large_budget`` whose model calls are not the plan's (VXBUDGET1), else None."""
    planned, given = plan.budgets.model_calls, getattr(budget, "model_calls", None)
    if type(given) is not int or given != planned:
        return f"budget: the job's budget allows {given} model calls, its plan {planned}"
    return None


def live_budget(plan, facts, size):
    """The ``large_budget`` of a live run of that size (VXBUDGET1): the envelope of the size, cut to the plan's
    caps; its model calls are the plan's. A small job is ``small_job_budget``, word for word. Nothing here opens
    the start of a medium or large job: the trial mark (``_Live._prepare``) does that."""
    from jarvis import work_live_boot
    from jarvis.work_controls import Budget, budget_for
    from jarvis.work_plan import Refusal

    if size == "small":
        return work_live_boot.small_job_budget(plan, facts)
    caps = plan.budgets
    if size == "medium":
        medium = budget_for("medium", model_calls=caps.model_calls)
        return Budget(min(medium.sessions, caps.worker_sessions),
                      min(medium.wall_seconds, caps.wall_clock_seconds), medium.model_calls)
    if size == "large":
        return Budget(caps.worker_sessions, caps.wall_clock_seconds, caps.model_calls)
    return Refusal("size_invalid", f"not a size: {size!r}")


def _how_to_run(plan, brief):
    """One line per automated example: its own command, as the plan (the text on the plan card) holds it.

    One below MAX_EXAMPLES, because the finish adds the run line itself. No text of a worker gets in here."""
    from jarvis import work_contract, work_deliver
    from jarvis.clarify import MAX_EXAMPLES

    lines, commands = [], work_contract._commands(plan)
    for item in work_contract.contract(brief).items[:MAX_EXAMPLES - 1]:
        try:
            line = f"Örnek {item.number}: {work_deliver._command(tuple(commands[item.check_id]))}"
            lines.append(work_deliver._line(line, "bad_how_to_run"))
        except (KeyError, work_deliver.DeliverRefused):  # a hand check, or a command that is no single line
            lines.append(f"Örnek {item.number}: {BY_HAND}")
    return tuple(lines)


def _live_word(word):
    """A refusal word of live_ports as the row knows it: trouble with a folder is one word, its own is the detail."""
    folder = (word.startswith(("stage_root", "work_root", "project_parent", "jarvis_repo", "home_"))
              or word == "folders_overlap" or word.endswith(("_in_home", "_in_jarvis_repo")))
    return f"root_invalid: {word}" if folder else word


def _live_world():
    """The programs and clocks of a live run. Built only behind the trial mark; tests put their own here."""
    from jarvis import brain_runtime, codex
    from jarvis.work_intake import _Runner

    # Both workers scrub the environment themselves before they start a program.
    return {"writer_runner": _Runner(LIVE_OUTPUT_CAP), "writer_environ": dict(os.environ),
            "writer_command": getattr(brain_runtime.production_config({}, Path.cwd()), "command", None),
            "reviewer_runner": _Runner(LIVE_OUTPUT_CAP), "reviewer_environ": dict(os.environ),
            "reviewer_exe": codex.codex_executable(), "home": Path.home(),
            "jarvis_repo": Path(__file__).resolve().parents[1], "clock": time.monotonic, "sleep": time.sleep}


def _answered(handle):
    """Whether the program of a runner handle ended well with an answer, read as the two workers read it: the
    result line of claude or an agent message of codex. Anything else has failed. Never waits."""
    if handle[0].poll() != 0:
        return False
    good = False
    for line in bytes(handle[2]).decode("utf-8", "replace").splitlines():
        try:
            said = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if type(said) is not dict:
            continue
        if said.get("type") in ("turn.failed", "error"):
            return False
        item = said.get("item")
        if "is_error" in said:
            good = said["is_error"] is False and said.get("subtype") == "success"
        elif type(item) is dict and item.get("type") == "agent_message":
            good = True
    return good


class _Live:
    """The live side of the one run of this child: its trial mark, its ports, its finish and the word of a refusal.

    ``on`` needs all three root flags. Even then nothing is built, and no program starts, without the trial mark
    of this run, boot and plan. One LivePorts per run and process: the running place in it belongs to the run."""

    def __init__(self, pairs, held):
        self.on = all(flag in pairs for flag in _LIVE)
        self.budget = None
        self._pairs, self._held = pairs, held
        self._reason = self._ports = self._kept = self._job = None
        self._pinned = None  # the hash of the plan that _load read: the ports and the finish work by that plan
        self._tried = False
        self._rows = ()  # the leased targets of the slice that runs now
        self._last = None  # gives (error bytes, exit code) of the last program or failed check, None after a good one
        self._broken = None  # the first unexpected error in the ports, in our own words

    def _say(self, word):
        self._reason = self._reason or "live: " + word  # the first refusal is the cause of the later ones

    def _crashed(self, exc):
        """An unexpected error in the ports: the row gets its type name, the report file also what is known of it."""
        self._say(f"ports_failed: {type(exc).__name__}")
        try:
            causes = _causes(str(exc))
        except Exception:  # noqa: BLE001 - an exception whose own text raises
            causes = []
        name = next((name for name in _ERRORS if name == type(exc).__name__), UNKNOWN)
        self._broken = self._broken or _capped([name], (("neden", causes),), MESSAGE_CAP)

    def _started(self, runner, handle):
        self._last = lambda: None if _answered(handle) else (runner.error_tail(handle)[0], handle[0].poll())

    def _checked(self, run_check):
        """``run_check`` as it is; what a check that failed said is searched for the report file."""
        def checked(argv, **kw):
            result = run_check(argv, **kw)
            if result.exit_code != 0 or result.timed_out:
                data = result.stderr.encode("utf-8", "replace")
                self._last = partial(tuple, (data, result.exit_code))
            return result
        return checked

    def cause(self, notes):
        """What a failed child leaves for the operator, in the report file only."""
        if self._broken is not None:
            notes["ports_error"] = self._broken
        if self._last is not None and (last := self._last()) is not None:
            notes["error_tail"] = _hints(*last)

    def _store(self):
        if self._kept is None:
            self._kept = _child_store(Path(self._pairs["--db"]))
        return self._kept

    def _mark(self, run_id):
        """The one rule "may live work go on": the trial mark of this run, of this boot and of the plan that is bound
        to it now and that the ports were built from, else None. Read again at every use, never kept."""
        from jarvis import job_sources

        mark = job_sources.read_trial(Path(self._pairs["--state"]), self._pairs["--boot"], run_id)
        bound = _latest(SimpleNamespace(memory=self._store()), run_id, "plan")
        if mark is None or mark["plan_hash"] != bound["plan_hash"]:
            return None
        return mark if self._pinned in (None, mark["plan_hash"]) else None

    def _may_finish(self, run_id):
        """``_mark`` for the finish step. The door has no click of his and so no mark: there the plan is enough."""
        if "--finish-only" not in self._pairs:
            return self._mark(run_id) is not None
        bound = _latest(SimpleNamespace(memory=self._store()), run_id, "plan")
        return self._pinned in (None, bound["plan_hash"])

    def _open(self, run_id):
        """``_may_finish`` for a poll: False, with its word, also when the mark or the ledger cannot be read."""
        try:
            if self._may_finish(run_id):
                return True
        except Exception:  # noqa: BLE001 - not known to be open is closed
            pass
        self._say("closed")
        return False

    def _load(self, run_id):
        """(plan, brief, project folder) of the run. Raises when the brief is not the one he approved."""
        from jarvis.work_plan import Plan

        if self._job is None:
            try:
                bound = _latest(SimpleNamespace(memory=self._store()), run_id, "plan")
            except StopIteration:  # a run without a plan has no bound hash
                bound = {}
            brief = _approved_brief(Path(self._pairs["--state"]), run_id, bound)
            if brief is None:
                self._say(BRIEF_CHANGED)
                raise ValueError("the brief is not the approved one")
            self._pinned, self._job = bound["plan_hash"], (Plan.from_dict(bound["plan"]), brief, Path(bound["project_root"]))
        return self._job

    def other_brief(self, run_id):
        """True when the brief is not the one he approved, asked before anything is written or called (LIVEBIND1).
        Another fault of the reading is not its matter: the start of the run meets it again and names it."""
        try:
            self._load(run_id)
        except Exception:  # noqa: BLE001 - only the word below is asked here
            return self._reason == f"live: {BRIEF_CHANGED}"
        return False

    def answer(self):
        """What he said on the accept cards of exactly this result, read from the store; None before a tap."""
        from jarvis import accept_store
        from jarvis.work_contract import contract

        run_id = self._pairs["--run"]
        plan, brief, root = self._load(run_id)
        commit = _result_commit(root, run_id)
        if commit is None:
            return None
        return accept_store.collected(Path(self._pairs["--answers"]).parent, run_id, plan.plan_hash,
                                      contract(brief).digest, commit)

    def prepare(self, run_id):
        """Builds the ports of the run, once. A misfit leaves its word and no ports, so core refuses the slice."""
        if self._tried:
            return
        self._tried = True
        try:
            self._prepare(run_id)
        except Exception as exc:  # noqa: BLE001 - a torn brief or ledger is an ending with a reason, not a crash
            self._crashed(exc)

    def _clock(self, run_id, mark, resumed):
        """The moment the wall time of the job counts from. The first live start writes its click to the run's own
        record, for the mark ends with its job. A run that goes on after a cut counts from that click, never from
        the new one; one that has no such row counts from its making. A row that cannot be written raises."""
        from jarvis.work_ledger import EventKind, WorkEvent, event_payload_json

        store = self._store()
        events = store.work_events(run_id)
        first = _first_click(events)
        if first is None:
            first = store.latest_work_run(run_id).created_at.isoformat() if resumed else mark["at"]
            store.append_work_event(WorkEvent(run_id, events[-1].seq + 1, EventKind.PROGRESS, _utc_now(), None,
                                              event_payload_json({LIVE_CLICK: first})))
        return first if resumed else mark["at"]

    def _prepare(self, run_id):
        mark = self._mark(run_id) if self.on else None
        if mark is None:
            return self._say("closed")
        size = mark["size"]
        if size not in ("small", "medium", "large"):
            return self._say("size_invalid")
        from jarvis import work_live_ports, work_ports
        from jarvis.clarify import render_readback
        from jarvis.work_plan import Refusal, classify

        payloads = [json.loads(e.payload_json) for e in self._store().work_events(run_id)]
        resumed = any(p.get("resumed") is True for p in payloads)
        plan, brief, root = self._load(run_id)
        misfit = _finish_misfit(self._pairs, run_id, root)
        if misfit is not None:
            return self._say(f"root_invalid: {misfit}")
        facts = _plan_facts(brief)  # live_ports refuses a folder that is not the run's
        if size != "small" and classify(facts, plan)[0] != size:  # small_job_budget asks this of a small mark
            return self._say("too_large")
        budget = live_budget(plan, facts, size)
        if isinstance(budget, Refusal):
            return self._say(budget.code)
        world = _live_world()
        for name in ("writer_runner", "reviewer_runner"):
            world[name].tell = partial(self._started, world[name])
        if not world["writer_command"]:
            return self._say("no_program")
        if not world["reviewer_exe"]:
            return self._say("no_reviewer")
        db, job = self._pairs["--db"], self._pairs["--job"]
        lease, stops = self._lease(run_id), jr.FileStopMarkStore(Path(self._pairs["--state"]))

        def stop_requested():
            marks = stops.load()
            if type(marks) is jr.Refused or job in marks:  # a file that cannot be read stops, as in _work
                return True
            return not self._open(run_id)

        def renew_lease():
            if n6_lease.renew(lease, self._held["held_lease"], DRIVER_TTL_S, time.time()) is None:
                return False
            for name in self._rows:  # these end sooner than a writer session: a lost one raises, and that stops it
                work_ports.keep_row(self._store(), name, run_id, self._pairs["--boot"], _utc_now,
                                    timedelta(seconds=ROW_LEASE_S))
            return True

        got = work_live_ports.live_ports(
            run_id=run_id, plan=plan, brief=render_readback(brief), project_parent=root.parent,
            project_name=root.name, stage_root=Path(self._pairs["--stage-root"]),
            work_root=Path(self._pairs["--work-root"]), store=self._store(), usage=lambda run: run_usage(db, run),
            fixtures={}, max_budget_usd=LIVE_USD, time_limit_s=LIVE_SESSION_S, stop_requested=stop_requested,
            renew_lease=renew_lease, now=_utc_now,
            started=self._clock(run_id, mark, resumed), budget=budget, size=size, **world)
        if isinstance(got, work_live_ports.Refused):
            return self._say(_live_word(got.reason))
        self._ports, self.budget = got, budget
        return None

    def _lease(self, run_id):
        return Path(self._pairs["--lease-dir"]) / f"{run_id}.json"

    def deps(self, run_id, step):
        """The ports of one slice for project_drive, or {}: core refuses a slice without its ports."""
        if self._ports is None:
            return {}
        try:
            from jarvis import work_live_boot, work_live_ports
            from jarvis.core import _lease_targets

            if self._mark(run_id) is None:
                self._say("closed")
                return {}
            plan = self._load(run_id)[0]
            misfit = budget_misfit(plan, self.budget)
            if misfit is not None:  # VXBUDGET1: the calls are counted against the plan's limit, not another one
                self._say(misfit)
                return {}
            self._rows = _lease_targets(plan.slices[step.ordinal - 1].targets)  # as core leases them
            got = self._ports(run_id, step)
            if isinstance(got, work_live_ports.Refused):
                self._say(_live_word(got.reason))
                return {}
            review = self._ports.review_of(step)
            boot = work_live_boot.boot_ports(self._store(), run_id, boot_id=self._pairs["--boot"],
                                             lease_path=self._lease(run_id), clock=_utc_now)
            if isinstance(boot, work_live_boot.BootRefused):
                self._say(f"boot: {boot.code}")
                return {}
            got["run_check"] = self._checked(got["run_check"])
            if len(plan.slices) > 1:
                self._tell_part(run_id, f"{step.ordinal}/{len(plan.slices)}")
            return {**got, **boot, "wrap_checks": review.wrap_checks, "wrap_regress": review.wrap_regress,
                    "model_call_cap": plan.budgets.model_calls}
        except Exception as exc:  # noqa: BLE001 - as in prepare
            self._crashed(exc)
            return {}

    def _tell_part(self, run_id, words):
        """PROJPAUSE1: which slice runs now, one atomic write next to the record of its step. The step of the
        slice before it goes first, so its last word never stands behind this number. Never raises."""
        records = Path(self._pairs["--work-root"], "projects")
        try:
            (records / f"step-{run_id}.txt").unlink(missing_ok=True)
            records.mkdir(parents=True, exist_ok=True)
            _put(records / f"part-{run_id}.txt", words.encode("ascii"))
        except OSError:
            pass  # the row then says less; the run goes on

    def finish(self, core, run_id, halt=None, answer=None):
        """The finish step of main. It runs the checks of the written program again, so it needs the mark too."""
        from jarvis import work_live_finish, work_live_ports
        from jarvis.notify import NotificationCore
        from jarvis.work_plan import Refusal

        self._reason = None  # the finish is asked twice when it is busy: the last word counts
        if not self._may_finish(run_id):
            self._say("closed")
            return Refusal("closed", "no trial mark of this run")
        store = self._store()
        notifier = NotificationCore(write=store.append_work_event, events=store.work_events)

        def notify(point, dedupe_key, step_key, seq=None):
            free = max((event.seq for event in store.work_events(run_id)), default=0) + 1
            return notifier.notify(run_id, point, dedupe_key, seq=free if seq is None else seq, at=_utc_now(),
                                   step_key=step_key)

        def told(seconds=0.0):  # asked before each check of the program and before the claim
            word = None if halt is None else halt(seconds)
            return word if word is not None or self._open(run_id) else "closed"

        work_live_ports._tell_step(  # pyright: ignore[reportPrivateUsage] - every end from here on is one of this step
            Path(self._pairs["--work-root"], "projects"), run_id, "delivery")
        plan, brief, root = self._load(run_id)
        state = Path(self._pairs["--state"])
        got = work_live_finish.finish(
            core, run_id, briefs=state, deliveries=Path(self._pairs["--delivery-root"]),
            scratch=Path(self._pairs["--work-root"]), boot_id=self._pairs["--boot"], clock=_utc_now, notify=notify,
            how_to_run=_how_to_run(plan, brief), answer=answer, halt=told)
        if isinstance(got, Refusal):
            folder = f": {root.name}-teslim-{run_id}" if got.code == "delivery_unknown" else ""
            self._say(got.code + folder)
        return got

    def release(self):
        """Gives the running place back after the last step. LivePorts keeps it while a session of the run lives."""
        if self._ports is not None:
            try:
                self._ports.release()
            except Exception:  # noqa: BLE001 - the place stays taken, which only refuses; the end word stands
                pass

    def end(self, end, notes):
        """The end word of the child: a live run is done only when the ledger says so, and fails with a word."""
        if end not in ("done", "failed"):
            return end
        if not self.on:
            if end == "failed" and self._reason is not None:
                notes["reason"] = self._reason
            return end
        state = self._state()
        if end == "done" and state == "done":
            self._name_delivery(notes)
            return end
        if state in ("paused", "failed"):
            self._name_stuck(notes)
        old = notes.get("reason")
        if self._reason is not None and (end == "failed" or self._reason == "live: closed"):  # also of a slice at rest
            notes["reason"] = self._reason
        elif end == "done" or type(old) is not str or not old.startswith("live: "):
            word = "needs_input" if end == "done" and state == "accepting" else _RUN_WORDS.get(state, "unfinished")
            if state == "blocked:budget":
                word = self._budget_word()
            if state == "failed" and "stuck" in notes:
                word = "stuck_twice"
            notes["reason"] = f"live: {word}: {old}" if old else f"live: {word}"
        return "failed"

    def _name_delivery(self, notes):
        """The folder name of the delivery for the row of the job, never its path. Said only when it is clean."""
        try:
            run_id = self._pairs["--run"]
            name = f"{self._load(run_id)[2].name}-teslim-{run_id}"
            clean = _redact(name)
            if len(name) <= REASON_CAP and name.isprintable() and clean.text == name and not clean.flagged:
                notes["delivery"] = name
        except Exception:  # noqa: BLE001 - the job is done either way, only its folder stays unnamed
            pass

    def _name_stuck(self, notes):
        """Where a paused run is stuck, as [number, count, gate]: the finding itself stays in the card."""
        from jarvis import work_card

        try:
            run_id, store = self._pairs["--run"], self._store()
            stuck = _stuck(store.latest_work_run(run_id), store.work_steps(run_id), store.work_events(run_id))
            if stuck is not None and work_card.stuck_words(*stuck[:3]):
                notes["stuck"] = list(stuck[:3])
        except Exception:  # noqa: BLE001 - the run stays paused either way, only the place stays unnamed
            pass

    def _budget_word(self):
        """Why a run stopped at its budget: its model calls, its sessions or its time, as the ledger counts them
        (LIVEBIND1); "paused" when none of them is known to be used up, as for the quota."""
        try:
            from jarvis.work_live_ports import _moment, run_sessions
            from jarvis.work_plan import classify
            from jarvis.work_ports import CALLS_USED_UP, model_calls

            run_id = self._pairs["--run"]
            used = model_calls(self._store(), run_id)
            if used is None or used >= self._load(run_id)[0].budgets.model_calls:
                return CALLS_USED_UP
            plan, brief, _ = self._load(run_id)
            facts = _plan_facts(brief)
            size = classify(facts, plan)[0]
            limit, events = live_budget(plan, facts, size), self._store().work_events(run_id)
            start = _moment(_first_click(events))  # the time first: a passed check counts as a review that time may stop
            if start is not None and (_utc_now() - start).total_seconds() >= limit.wall_seconds:
                return "time_used_up"
            count = run_sessions(run_usage(self._pairs["--db"], run_id), events)  # as the stop counts them
            if count is not None and count >= limit.sessions:
                return "sessions_used_up"
        except Exception:  # noqa: BLE001 - the reason is unknown, the run stays stopped either way
            pass
        return "paused"

    def _state(self):
        try:
            return self._store().latest_work_run(self._pairs["--run"]).state.value
        except Exception:  # noqa: BLE001 - a run that cannot be read is not known to be done
            return ""


def _result_commit(root, run_id):
    """The commit of the run's own branch, read as the finish step reads it."""
    from jarvis import work_finish

    asked: Any = SimpleNamespace(root=root, run_id=run_id)
    return work_finish._Call._branch_commit(asked)


def _not_stopped(run_id, marks):
    """No job of this run has a stop mark of his (``marks``). Marks that cannot be read count as a stop."""
    from jarvis.job_sources import run_job_prefix

    return type(marks) is set and not any(mark.startswith(run_job_prefix(run_id)) for mark in marks)


def _swept(memory, run, marks):
    """Was this run waiting for his acceptance, or for its delivery, when a start of the service took it?
    Not when he had asked it to stop (``marks``, his stop marks) and the start came before the child saw it."""
    from jarvis.work_ledger import RunState

    if run is None or run.state is not RunState.INTERRUPTED \
            or run.resume_state not in (RunState.ACCEPTING, RunState.INTEGRATING) \
            or not _not_stopped(run.run_id, marks):
        return False
    for event in reversed(memory.work_events(run.run_id)):  # the notice of the sweep is written after the sweep
        payload = json.loads(event.payload_json)
        if isinstance(payload, dict) and payload.get("to") == RunState.INTERRUPTED.value:
            return "old_boot_id" in payload
    return False


def _waiting(pairs):
    """The mode "waiting": what an accept card needs of each run that waits for one, or for its delivery.
    Everything is from the ledger, the kept brief and the run's branch; nothing is written but the report.
    The runs of --first come first, so that the cap never leaves out the one the caller asks about.
    The host goes on by itself with a run that needs no answer of his, in a new job that does not know the stop
    of the job before: a run with a stop mark is left out here, so that nothing he stopped goes on without him.
    When the stop marks cannot be read no run is told of, whatever its state: the next scan reads them again."""
    from jarvis import work_intake

    first, why = _first(pairs), {}
    try:
        store = work_intake._ReadOnlyStore(pairs["--db"])
        runs = sorted(store.work_runs_open(), key=lambda run: run.run_id not in first)
        marks = jr.FileStopMarkStore(Path(pairs["--state"])).load()
        end = "done"
        if type(marks) is not set:
            runs, end, why = [], "failed", {"reason": "the stop marks cannot be read"}
    except Exception:  # noqa: BLE001 - as main: the report says how it ended
        runs, end = [], "failed"
    known = []
    for run in runs:
        if len(known) == WAITING_CAP:
            break  # the facts of a run are costly
        try:
            waits = run.state.value in _LAST and _not_stopped(run.run_id, marks) or _swept(store, run, marks)
            facts = _waiting_facts(pairs, store, run) if waits else None
        except Exception:  # noqa: BLE001 - one torn run hides no other
            continue
        if facts is not None:
            known.append(facts)
    wrote = work_intake._report(pairs["--report"], end, {**why, "runs": known})
    return 0 if wrote and end == "done" else 1


_LAST = ("accepting", "integrating")


def _waiting_facts(pairs, store, run):
    """What the report says of this run, or None: its checks are running and it has no example for him."""
    from jarvis import work_intake
    from jarvis.work_contract import contract

    live = _Live({**pairs, "--run": run.run_id}, {})
    live._kept = store  # read only: this mode writes nothing to the ledger
    plan, brief, root = live._load(run.run_id)
    read = contract(brief)
    stored = _latest(SimpleNamespace(memory=store), run.run_id, "plan")
    if read.digest != stored.get("brief_hash"):  # as the finish step: no card shows another brief than the run's
        raise ValueError("this is not the brief of the run")
    numbers = sorted(item.number for item in read.items if item.manual)
    state = run.state.value if run.state.value in _LAST else run.resume_state.value
    if state == "accepting" and not numbers:
        if run.state.value in _LAST:
            return None
        state = "integrating"  # swept during its checks: it needs no word of his, only to go on to its end
    commit = _result_commit(root, run.run_id)
    if commit is None:
        raise ValueError("the run has no result")
    return {"run": run.run_id, "state": state, "plan_hash": plan.plan_hash, "brief_hash": read.digest,
            "commit": commit, "plan_size": work_intake._stored_size(stored, brief),
            "numbers": numbers}


def _finish_misfit(pairs, run_id, root):
    """The folder that the finish step would refuse, by its own rules, else None: told before a program starts."""
    from jarvis import work_deliver, work_live_finish

    asked: Any = SimpleNamespace(briefs=Path(pairs["--state"]), deliveries=Path(pairs["--delivery-root"]),
                                 scratch=Path(pairs["--work-root"]), run_id=run_id)
    rules = work_live_finish._Live
    for name, word in (("deliveries", "delivery_root"), ("briefs", "state"), ("scratch", "work_root_invalid")):
        if rules._folder_refusal(asked, name) is not None:
            return word
    try:
        place = work_deliver._plain(rules._place(asked, str(root)))
        if root.exists():  # a project folder that is not there yet holds no delivery root
            work_deliver._outside(root, place)
    except (work_deliver.DeliverRefused, OSError):
        return "delivery_root"
    return None


def _utc_now():
    return datetime.now(timezone.utc)


def _production(argv):
    """The keyword arguments of main for a real child. Each part is built only when the run asks for it,
    so a run that is unknown, busy or stopped builds nothing. main checks the two paths before it uses them."""
    held, pairs = {}, _pairs(argv) or {}
    live = _Live(pairs, held)

    def quota():
        return quota_known(pairs.get("--usage-status"), pairs.get("--usage-ledger"), time.time())

    def drive(run_id, step):
        from jarvis import work_provider

        targets = run_grant(pairs["--db"], run_id, datetime.now(timezone.utc))
        if targets:
            live.prepare(run_id)
        made = work_provider.project_drive(
            boot_id=pairs["--boot"], clock=lambda: datetime.now(timezone.utc),
            lease=timedelta(seconds=ROW_LEASE_S),
            granted_targets=targets,
            usage=lambda run: run_usage(pairs["--db"], run) if quota() else None,
            quota_available=quota, deps=live.deps, held=held, large_budget=live.budget)
        return made(run_id, step) if callable(made) else made

    def steps(core, run_id):
        from jarvis import work_provider

        return work_provider.slice_steps()(core, run_id)

    made = {"drive": drive, "steps": steps, "held": held, "redact": _redact, "live": live,
            "git": _job_git(pairs.get("--db"), pairs.get("--run")),
            "inbox": pairs.get("--inbox"), "snapshot": pairs.get("--snapshot")}
    if live.on:
        made["finish"] = live.finish  # together with the ports, never alone
        if "--answers" in pairs:
            made["answer"] = live.answer
    return made


if __name__ == "__main__":
    try:  # no child text reaches a window: the report file is the only channel back
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    except OSError:
        pass
    sys.exit(main(sys.argv[1:], **_production(sys.argv[1:])))
