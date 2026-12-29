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

AC2CHILD1: run as a program it passes the work_provider drive and steps. AC2WIRE2: the grant of a slice is
what run_grant reads in the ledger of the run, and the quota comes from the two files of --usage-status and
--usage-ledger; a run without them has no known quota.

AC7CHILD1, off unless the caller passes ``finish``: the finish step, after the last slice. The end word
then comes from the stored state of the run, and the report may also hold a reason and a count of lost
notices.

AC2LIVEWIRE1, off unless --stage-root, --work-root and --delivery-root are all given: the live ports and the
finish step, always together. Also then nothing live is built or started without the trial mark of this one run
(job_sources.read_trial), so an approved plan without it ends "failed" with a ``live: `` reason, never "done".

TRIALCAUSE1: a live run that failed leaves its cause in the report file: ``error_tail``, the last error text of the
program that failed, and ``ports_error``, the message of an unexpected error in the ports. A text that may hold a
secret is withheld whole; then only fixed words of our own, the exit code and the size say what it was about.
Both are for the operator and stay in that file: job_sources.read_work_report never hands them on.
"""
from __future__ import annotations

import itertools
import json
import os
import re
import sys
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from jarvis import job_registry as jr
from jarvis import n6_lease

ENDS = ("done", "interrupted", "busy", "failed", "unknown_run", "no_db", "bad_args", "no_drive")
WAITS = "waits"  # internal, never an end word: a stop that only the finish step may settle
DRIVER_TTL_S = 1800.0  # the work_ports driver lease TTL: one lease file, one driver per run
ROW_LEASE_S = 900.0  # the ledger lease of a target: contracts.MAX_JOB_LEASE, a longer one is refused
RUNS_CAP = 64
REPORT_CAP = 4096  # == job_sources.REPORT_CAP: the reader drops a longer report whole
REASON_CAP = 200  # characters; escaped they stay far below REPORT_CAP
LOST_CAP = 99
TAIL_CAP = 2000  # == work_intake.ERROR_CAP and job_sources.TAIL_CAP: bytes read, and characters written
MESSAGE_CAP = 300  # characters of an exception message, without its type name
UNREADABLE = "okunamadı"
WITHHELD = "[gizli içerik olabilir: metin yazılmadı]"
LONG_RUN = "[uzun dizi]"
_SEQUENCE = re.compile(r"(?:\x1b[\]PX^_]|[\x90\x98\x9d-\x9f])[^\x07\x1b\x90\x98\x9c-\x9f]*(?:\x07|\x1b\\|\x9c)"
                       r"|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]")
_ESCAPE = re.compile(r"(?:\\x[0-9A-Fa-f]{2})+|\\u[0-9A-Fa-f]{4}")
_BOUNDARY = re.compile(r"-----\s*(?:begin|end)|passw")
_NAMING = re.compile("password|passwd|pwd|passphrase|parola|[s\ufffd][i\ufffd]fre|secret|credential|authori[sz]ation"
                     "|bearer|apikey|anahtar|privatekey|cookie|sessionkey")
_LABEL = re.compile("token|key")  # names a secret only in front of something like a value
_PLAIN_KEY = re.compile("error|board|word")  # KeyError, keyboard, keyword: the word goes on without a gap
_RUN = re.compile(r"[A-Za-z0-9+/=_-]{24,}")
_PATH = re.compile(r"[A-Za-z]:[\\/][\w.\\/~@+:-]*|[\w.\\/~@+-]*\.\w{1,5}(?::\d+)*")
_AROUND = "\"'`()[]{}<>,;:!?."  # what a sentence or a program puts around a word
_CAUSES = {  # the only words written of a withheld text; searched in its letters alone
    "rate limit": ("ratelimit",), "overloaded": ("overloaded",), "timeout": ("timeout", "timedout"),
    "not found": ("notfound", "nosuchfile"), "permission denied": ("permissiondenied", "permissionerror"),
    "context too long": ("contexttoolong", "promptistoolong", "contextlength"),
    "network": ("network", "connectionerror", "connectionrefused", "connectionreset"),
    "usage limit": ("usagelimit", "weeklylimit", "hityourlimit"),
    "authentication failed": ("authenticationfailed", "authenticationerror"),
    "invalid api key": ("invalidapikey", "invalidxapikey"),
    "max tokens": ("maxtokens", "maxoutputtokens", "tokenlimit", "tokensexceeded", "tokenmaximum")}
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", re.ASCII)
_BOOT = re.compile(r"[0-9a-f]{16}", re.ASCII)
_ITEM_RUN = re.compile(r"item-([0-9a-f]{16})(?:-[0-9]+)?", re.ASCII)  # the run ids of the intake
LIVE_USD = 5.0  # the claude budget of one writer session
LIVE_SESSION_S = 1800.0  # the longest writer session
LIVE_OUTPUT_CAP = 8 * 1024 * 1024
BY_HAND = "elle bakılacak"  # an example without a command
_RUN_WORDS = {"needs_input": "needs_input", "paused": "paused", "blocked:budget": "paused", "failed": "run_failed"}
_COMMON = ("--mode", "--db", "--state", "--lease-dir", "--boot", "--report")
_PARTS = frozenset(("--inbox", "--snapshot"))
_USAGE = frozenset(("--usage-status", "--usage-ledger"))  # optional: without them the quota is unknown
_LIVE = ("--stage-root", "--work-root", "--delivery-root")  # == job_sources.LIVE_FLAGS; one missing: live is off
_FLAGS = {"recover": frozenset(_COMMON), "run": frozenset(_COMMON + ("--run", "--job")) | _PARTS | _USAGE
          | frozenset(_LIVE)}


def _pairs(argv):
    """{flag: value} when argv is exactly one known flag set with non-empty values, else None.

    A run that lacks one of _PARTS still parses, so that _values_ok can refuse it in the report. One that
    lacks _USAGE is whole: its quota is unknown. One that lacks a root of _LIVE is whole too: live is off."""
    if type(argv) is not list or len(argv) % 2 or not all(type(a) is str for a in argv):
        return None
    pairs = dict(zip(argv[0::2], argv[1::2]))
    flags = _FLAGS.get(pairs.get("--mode"))
    if flags is None or len(pairs) * 2 != len(argv) or set(pairs) | (flags & (_PARTS | _USAGE | set(_LIVE))) != flags:
        return None
    if any(not v or "\x00" in v for v in pairs.values()) or not pairs["--report"].endswith(".json"):
        return None
    return pairs


def _values_ok(pairs):
    if not _BOOT.fullmatch(pairs["--boot"]):
        return False
    if any(flag in pairs and not Path(pairs[flag]).is_absolute() for flag in _LIVE):
        return False  # the child has no working folder that means anything
    return pairs["--mode"] == "recover" or (_RUN_ID.fullmatch(pairs["--run"]) is not None
                                            and jr._id_ok(pairs["--job"]) and _parts_ok(pairs))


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


def _extras(notes):
    """The optional report keys, in the only form job_sources.read_work_report takes. The reason is not
    redacted: it can quote an example of the brief, as the ledger does. No window shows it."""
    said = notes.get("reason", "")
    if type(said) is not str:  # str() of a deeply nested value can raise, and then no report is written
        said = "the reason is not text"
    reason = "".join(c if c.isprintable() else " " for c in said)[:REASON_CAP]
    lost = min(notes.get("lost_notices", 0), LOST_CAP)
    return {**({"reason": reason} if reason else {}), **({"lost_notices": lost} if lost else {})}


def _redact(text):
    from jarvis import talk_tg_wire

    return talk_tg_wire.speech_redactor()(text)  # the redactor of the PC speech path


def _unescaped(match):
    code = match[0]
    if code[1] == "u":
        return chr(int(code[2:], 16))
    raw = bytes.fromhex(code.replace("\\x", ""))
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1254", "replace")


def _printed(text, payload):
    """``text`` without terminal sequences, control and format characters. With ``payload`` only the control
    characters go, so what a sequence held or took is still there to be judged."""
    if not payload:
        text = _SEQUENCE.sub("", text)
    text = text.replace("\u2028", "\n").replace("\u2029", "\n")
    return "".join(c for c in text if c == "\n" or unicodedata.category(c) not in ("Cc", "Cf"))


def _view(text, payload=False):
    """The one form of a text that is judged and kept: what a terminal shows, escapes read once, letters without
    their marks."""
    text = _ESCAPE.sub(_unescaped, _printed(text, payload))
    text = text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace")  # joins escaped pairs
    text = unicodedata.normalize("NFKD", _printed(text, payload))
    return "".join(c for c in text if unicodedata.category(c)[0] != "M").replace("\u0131", "i")


def _valued(word):
    word = word.strip("\"'`()[]{}<>.,;!?\ufffd")
    return len(word) >= 16 or len(word) >= 4 and any(c.isdigit() for c in word)


def _labelled(view, letters, at):
    """Whether a "token" or a "key" stands in front of a separator or a value, on its line or the next one."""
    judged = -1
    for hit in _LABEL.finditer(letters):
        start = at[hit.end() - 1] + 1
        if start <= judged or hit[0] == "key" and _PLAIN_KEY.match(view, start):
            continue  # the first one on a line has judged all that follows on it
        judged = view.find("\n", start)
        judged = len(view) if judged < 0 else judged
        rest = view[start:judged]
        below = re.compile(r"\s*(\S*)").match(view, judged)[1]
        if re.search("[:=|>]", rest) or any(map(_valued, rest.split())) or below[:1] in tuple(":=|>") or _valued(below):
            return True
    return False


def _named(view):
    """Whether a text names a secret anywhere; a word that is split, also over a line end, is still seen."""
    view = view.casefold()
    at = [n for n, c in enumerate(view) if c.isalpha()]
    letters = "".join(view[n] for n in at)
    for line in view.split("\n"):
        line = "".join(c for c in line if c.isalpha())
        if 0 <= line.find("begin") < line.rfind("key"):
            return True
    return bool(_BOUNDARY.search(view) or _NAMING.search(letters) or _labelled(view, letters, at)
                or _NAMING.search("".join(c for c in view if c.isalpha() or c == "\ufffd")))


def _secretlike(run):
    return len(run) >= 24 and any(c.isdigit() for c in run) and any(c.isalpha() for c in run)


def _short_word(match):
    """A word with its long runs replaced; only a path is judged by its parts, as base64 holds slashes too."""
    word = match[0]
    parts = "/" if _PATH.fullmatch(word.strip(_AROUND)) else None
    return _RUN.sub(lambda run: "/".join(LONG_RUN if _secretlike(part) else part for part in run[0].split(parts)), word)


def _facts(code, size):
    return (f"çıkış kodu {code}, " if code is not None else "") + f"{size} bayt"


def _withheld(view, facts, marker=WITHHELD):
    """What stands for a text that may hold a secret: nothing of the text, only our own words. The causes are
    last: a report without room cuts from the front."""
    letters = "".join(c for c in view.casefold() if c.isalpha())
    causes = ", ".join(cause for cause, forms in _CAUSES.items() if any(form in letters for form in forms))
    return "; ".join(part for part in (marker, facts, causes and "neden: " + causes) if part)


def _clean(text, cut=False, facts=""):
    """Program or exception text as the report file may hold it. Judged whole: a text that may hold a secret is
    withheld whole, with ``facts`` and the known causes in its place; the rest goes through the redactor. ``cut``:
    the text starts inside a line; that line goes, and the next one, which it may have named. Never raises."""
    try:
        view = _view(text)
        if _named(view) or _named(_view(text, True)):
            return _withheld(view, facts)
        lines = [line.rstrip() for line in view.split("\n") if line.strip()]
        short = [re.sub(r"\S+", _short_word, line) for line in lines]
        long = [line != kept for line, kept in zip(lines, short)]
        if any(map(all, zip(long, long[1:]))):  # the body of a key without its boundary lines
            return _withheld(view, facts)
        if not lines:
            return UNREADABLE if text.strip() else ""
        if cut and not (lines := lines[2 if view.split("\n", 1)[0].strip() else 1:]):
            return _withheld(view, facts)
        shown = [UNREADABLE if "\ufffd" in line else line for line in lines]
        said = _redact("\n".join(shown)).text  # it sees the long runs too: they may be what it knows
        if said != "\n".join(shown):
            return _withheld(view, facts, said)
        return "\n".join(re.sub(r"\S+", _short_word, line) for line in shown)
    except Exception:  # noqa: BLE001 - what is not known to be clean is not written; a refusal has no text
        return _withheld("", facts)


def _cause(notes, room):
    """The two cause keys in ``room`` bytes of JSON: the oldest error text goes first, then the message."""
    cause = {key: notes[key] for key in ("ports_error", "error_tail") if notes.get(key)}
    while cause and (over := len(json.dumps(cause, ensure_ascii=True)) - room) > 0:
        tail = cause.pop("error_tail", None)
        if tail is None:
            return {}
        if tail := tail[over // 12 + 1:]:  # one character is at most 12 bytes of JSON
            cause["error_tail"] = tail
    return cause


def _report(path, end, runs, notes=None):
    """One ASCII JSON line of at most REPORT_CAP bytes (the cause drops first, then the oldest run ids), written
    whole (temp file then replace); False when it cannot be."""
    try:
        extras = _extras(notes or {})
        line = json.dumps({"end": end, "runs": runs, **extras}, ensure_ascii=True) + "\n"
        extras.update(_cause(notes or {}, REPORT_CAP - len(line)))  # its two braces are the ", " that joins it
        line = json.dumps({"end": end, "runs": runs, **extras}, ensure_ascii=True) + "\n"
        while len(line) > REPORT_CAP and runs:
            runs = runs[1:]
            line = json.dumps({"end": end, "runs": runs, **extras}, ensure_ascii=True) + "\n"
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_bytes(line.encode("ascii"))  # bytes: text mode on Windows turns "\n" into "\r\n", one past the cap
        os.replace(tmp, target)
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

    ``answer()`` gives the operator's answer from the accept card, or None while there is none. It is asked,
    and passed to ``finish`` as ``answer=``, only while the run is ACCEPTING.

    ``live`` is the _Live of a real child: it says why a live run did not start or was not done."""
    pairs = _pairs(argv)
    if pairs is None:
        return 2
    notes = {}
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
    _report(pairs["--report"], end, runs, notes)
    return 0 if end == "done" else 1


def _now_after(run):
    now = datetime.now(timezone.utc)
    return max(now, run.updated_at) if run is not None else now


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


def _row(memory, run_id, job_id, redact, git):
    """The run's row now, with the preview of its newest checkpoint, or work_card's refusal."""
    from jarvis import work_card, work_preview

    got = work_preview.build_preview(_checkpoint(memory.work_events(run_id)), git, redact)
    preview = got.text if type(got) is work_preview.Preview else ""  # refused, or no checkpoint yet
    run = memory.latest_work_run(run_id)  # after git, which may take long: the row says it is true now
    return work_card.build_row(run, memory.work_steps(run_id), job_id=job_id, at=_now_after(run),
                               redact=redact, preview=preview)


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
    from jarvis.memory import SQLiteMemoryStore
    from jarvis.registry import ToolRegistry
    from jarvis.work_ledger import EventKind, RunState, WorkLedgerError, advance_run

    core = AgentCore(ToolRegistry(), SQLiteMemoryStore(db))
    boot = pairs["--boot"]
    if pairs["--mode"] == "recover":
        runs = core.recover_project_runs(boot, now=datetime.now(timezone.utc))
        return "done", [r for r in runs if type(r) is str and _RUN_ID.fullmatch(r)][-RUNS_CAP:]
    run_id, job_id = pairs["--run"], pairs["--job"]
    if core.memory.latest_work_run(run_id) is None:
        return "unknown_run", []
    core.project_drive = drive if inbox is None else _with_corrections(drive, inbox, run_id)
    path = Path(pairs["--lease-dir"]) / f"{run_id}.json"
    lease = n6_lease.acquire(path, boot, run_id, DRIVER_TTL_S, time.time())
    if lease is None:
        return "busy", []  # another driver holds this run (or held it and died before its TTL)
    if held is not None:
        # Once is enough: a renewal keeps the epoch, and the lease file has the newest expiry.
        held.update(lease_dir=path.parent, held_lease=lease)
    stops = jr.FileStopMarkStore(Path(pairs["--state"]))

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
        events = core.memory.work_events(run_id) if job_id in marks else []  # before the run: never newer than it
        run = core.memory.latest_work_run(run_id)
        if job_id in marks:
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
        if run is None or run.state is RunState.INTERRUPTED:
            return "interrupted"  # a newer boot's recovery took the run: stop driving it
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
                    got = finish(core, run_id, halt=halt, **told)
                except Exception as exc:  # noqa: BLE001 - the stored state still decides
                    got = Refusal("unavailable", f"the finish step stopped: {type(exc).__name__}")
                if type(got) in (Finished, LostRefusal) and type(got.lost) is int and got.lost > 0:
                    notes["lost_notices"] = notes.get("lost_notices", 0) + got.lost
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
                return "done"  # it waits for the operator's acceptance
        notes["reason"] = reason or f"the run is {now.value}"
        return "failed"

    try:
        end = stopped()  # also before the first step: an empty steps list never ends "done" unchecked
        if end not in (None, WAITS):
            return end, []
        # Past the slices: core refuses each of them, also one whose child died before its task was saved.
        slices = () if state() in (RunState.ACCEPTING, RunState.INTEGRATING) else steps(core, run_id)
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
                    raise
                end = stopped()
                if end in (None, WAITS):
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
                n6_lease.release(path, lease, time.time())


def _latest(core, run_id, key):
    """The newest payload of the run that has ``key``; StopIteration when there is none."""
    return next(p for e in reversed(core.memory.work_events(run_id)) if key in (p := json.loads(e.payload_json)))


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
        from jarvis.work_plan import Plan, validate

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
        if validate(plan, root, jarvis_repo=bound["jarvis_repo"]):  # a target outside the run's own folder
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

    # shortcut: no record of model calls exists, so they count as 0; read them here once a worker writes them.
    try:
        steps = SQLiteMemoryStore(Path(db)).work_steps(run_id)
        return Usage(sessions=sum(s.attempt - (s.state is StepState.PENDING) for s in steps))
    except Exception:  # noqa: BLE001 - an unreadable count is unknown
        return None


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
        self._last = None  # gives (error bytes, cut, exit code) of the last program or failed check
        self._broken = None  # type name and message of the first unexpected error in the ports

    def _say(self, word):
        self._reason = self._reason or "live: " + word  # the first refusal is the cause of the later ones

    def _crashed(self, exc):
        """An unexpected error in the ports: the row gets its type name, only the report file its message."""
        self._say(f"ports_failed: {type(exc).__name__}")
        try:
            said = str(exc)
            said = " ".join(_clean(said, facts=_facts(None, len(said.encode("utf-8", "replace")))).split("\n"))[:MESSAGE_CAP]
        except Exception:  # noqa: BLE001 - an exception whose own text raises
            said = UNREADABLE
        self._broken = self._broken or f"{type(exc).__name__}: {said}"

    def _started(self, runner, handle):
        self._last = lambda: ((b"", False, None) if _answered(handle)
                              else (*runner.error_tail(handle), handle[0].poll()))

    def _checked(self, run_check):
        """``run_check`` as it is; the error text of a check that failed is kept for the report file."""
        def checked(argv, **kw):
            result = run_check(argv, **kw)
            if result.exit_code != 0 or result.timed_out:
                data = result.stderr.encode("utf-8", "replace")  # all of it: the cut comes after the judgement
                self._last = partial(tuple, (data, False, result.exit_code))
            return result
        return checked

    def cause(self, notes):
        """What a failed child leaves for the operator, in the report file only."""
        if self._broken is not None:
            notes["ports_error"] = self._broken
        if self._last is not None:
            data, cut, code = self._last()
            said = _clean(data.decode("utf-8", "replace"), cut, _facts(code, len(data)))
            if len(said) > TAIL_CAP:
                said = said[-TAIL_CAP:].partition("\n")[2] or said[-TAIL_CAP:]  # no half line at the start
            notes["error_tail"] = said

    def _store(self):
        if self._kept is None:
            from jarvis.memory import SQLiteMemoryStore

            self._kept = SQLiteMemoryStore(Path(self._pairs["--db"]))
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

    def _open(self, run_id):
        """``_mark`` for a poll: False, with its word, also when the mark or the ledger cannot be read."""
        try:
            if self._mark(run_id) is not None:
                return True
        except Exception:  # noqa: BLE001 - not known to be open is closed
            pass
        self._say("closed")
        return False

    def _load(self, run_id):
        """(plan, brief, project folder) of the run. Raises when the brief is not there whole."""
        from jarvis import work_brief_store, work_intake
        from jarvis.work_plan import Plan

        if self._job is None:
            state, item = Path(self._pairs["--state"]), _ITEM_RUN.fullmatch(run_id).group(1)
            if work_brief_store.read_brief_state(state, item) != "ready":
                raise ValueError("the brief is not ready")
            brief = work_intake._read_brief(state / work_brief_store.DIR_NAME / f"{item}.json")
            brief = replace(brief, target_location=work_intake._real_target(brief.target_location))
            bound = _latest(SimpleNamespace(memory=self._store()), run_id, "plan")
            self._job = Plan.from_dict(bound["plan"]), brief, Path(bound["project_root"])
            self._pinned = bound["plan_hash"]
        return self._job

    def prepare(self, run_id):
        """Builds the ports of the run, once. A misfit leaves its word and no ports, so core refuses the slice."""
        if self._tried:
            return
        self._tried = True
        try:
            self._prepare(run_id)
        except Exception as exc:  # noqa: BLE001 - a torn brief or ledger is an ending with a reason, not a crash
            self._crashed(exc)

    def _prepare(self, run_id):
        mark = self._mark(run_id) if self.on else None
        if mark is None:
            return self._say("closed")
        if mark["size"] != "small":
            return self._say("too_large")
        from jarvis import work_live_boot, work_live_ports, work_planner, work_ports
        from jarvis.clarify import render_readback
        from jarvis.work_plan import Refusal

        plan, brief, root = self._load(run_id)
        misfit = _finish_misfit(self._pairs, run_id, root)
        if misfit is not None:
            return self._say(f"root_invalid: {misfit}")
        known = work_planner.brief_facts(brief, large_forced=False)[1]
        # The mark keeps the size that the intake read before the project folder was made. The folder is there from
        # the first start on, and would make a small job medium. live_ports refuses a folder that is not the run's.
        budget = work_live_boot.small_job_budget(plan, {**known, "existing_repo": False})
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
            renew_lease=renew_lease, now=_utc_now, **world)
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
            self._rows = _lease_targets(self._load(run_id)[0].slices[step.ordinal - 1].targets)  # as core leases them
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
            return {**got, **boot, "wrap_checks": review.wrap_checks, "wrap_regress": review.wrap_regress}
        except Exception as exc:  # noqa: BLE001 - as in prepare
            self._crashed(exc)
            return {}

    def finish(self, core, run_id, halt=None, answer=None):
        """The finish step of main. It runs the checks of the written program again, so it needs the mark too."""
        from jarvis import work_live_finish
        from jarvis.notify import NotificationCore
        from jarvis.work_plan import Refusal

        self._reason = None  # the finish is asked twice when it is busy: the last word counts
        if self._mark(run_id) is None:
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
            return end
        old = notes.get("reason")
        if self._reason is not None and (end == "failed" or self._reason == "live: closed"):  # also of a slice at rest
            notes["reason"] = self._reason
        elif end == "done" or type(old) is not str or not old.startswith("live: "):
            word = "needs_input" if end == "done" and state == "accepting" else _RUN_WORDS.get(state, "unfinished")
            notes["reason"] = f"live: {word}: {old}" if old else f"live: {word}"
        return "failed"

    def _state(self):
        try:
            return self._store().latest_work_run(self._pairs["--run"]).state.value
        except Exception:  # noqa: BLE001 - a run that cannot be read is not known to be done
            return ""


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

    # shortcut: no git runner reaches a child yet, so the preview in the snapshot is empty.
    made = {"drive": drive, "steps": steps, "held": held, "redact": _redact, "live": live,
            "inbox": pairs.get("--inbox"), "snapshot": pairs.get("--snapshot")}
    if live.on:
        made["finish"] = live.finish  # together with the ports, never alone
    return made


if __name__ == "__main__":
    try:  # no child text reaches a window: the report file is the only channel back
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115
    except OSError:
        pass
    sys.exit(main(sys.argv[1:], **_production(sys.argv[1:])))
