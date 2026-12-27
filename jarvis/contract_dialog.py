"""AC7DIALOG1: the clarify dialog for the window, one chat turn per child process.

``ContractDialog`` (parent side) starts one owned child per turn and gets back an ``Answer`` or a typed
``Refusal``; it never opens the ledger. ``main`` (child side) opens the ledger it is given and calls
``core.clarify_turn`` unchanged, on the core that its caller opens (``open_core(db)``): the window's
service imports this module and must not reach the core through it. The brief lives in the ledger, so a crashed child loses one turn, not
the brief. What the core keeps in memory only (an idea not yet confirmed) and what the ledger cannot
know (which read-back was really shown) is kept by the parent and sent along with each turn. The
window says what it displayed with ``ContractDialog.shown``: a read-back that was only returned is
not shown yet, and a "evet" then brings it again. A turn reads its run once and saves only while the
ledger still stands there: when another writer comes between, the turn fails and nothing is approved.

A typed "evet" stays the read-back approval. For small and medium jobs it comes before the plan
exists: it approves the example texts, not the check commands. The caller supplies the
command that runs ``main`` with the real models (``jarvis/start_dialog.py``).
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time

from jarvis import clarify, owned_process
from jarvis.work_plan import Refusal

ENDS = ("answered", "failed", "no_model", "no_db", "bad_request")
TEXT_CAP = 8_000  # == conversation.TURN_MAX_CHARS
ID_CAP = 200
TURN_CAP = 10**9
REQUEST_CAP = 256 * 1024  # two texts of TEXT_CAP characters, escaped
REPORT_CAP = 4 * 1024 * 1024  # a full read-back and its examples, escaped
TIMEOUT_S = 1800.0
MAX_TIMEOUT_S = 4 * 3600.0
_POLL_S = 0.05
_RENAME_REFUSES = os.name == "nt"  # elsewhere a rename replaces an existing file
_FLAGS = {"--db", "--request", "--report"}
_FIELDS = {"conversation_id", "text", "turn", "boot_id", "pending", "seen"}
_BOOT = re.compile(r"[0-9a-f]{16}", re.ASCII)
_HASH = re.compile(r"[0-9a-f]{64}", re.ASCII)


@dataclass(frozen=True)
class Answer:
    """One answered turn. reply None = ordinary chat, the dialog leaves the message alone.
    examples and brief_hash are set only while a read-back waits for its "evet"; once the window
    displays such a reply it says so with ``ContractDialog.shown``."""
    reply: str | None
    examples: tuple[clarify.AcceptanceExample, ...] = ()
    brief_hash: str | None = None


def _text_ok(value, cap):
    if type(value) is not str or len(value) > cap or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # a lone surrogate cannot be stored
        return False
    return True


def _request_ok(got):
    """The one shape both sides accept: checked before the child starts and again inside it."""
    return (type(got) is dict and set(got) == _FIELDS
            and _text_ok(got["conversation_id"], ID_CAP)
            and _text_ok(got["text"], TEXT_CAP)
            and type(got["turn"]) is int and 1 <= got["turn"] <= TURN_CAP
            and type(got["boot_id"]) is str and _BOOT.fullmatch(got["boot_id"]) is not None
            and (got["pending"] is None or _text_ok(got["pending"], TEXT_CAP))
            and (got["seen"] is None
                 or type(got["seen"]) is str and _HASH.fullmatch(got["seen"]) is not None))


def _unique(pairs):
    got = dict(pairs)
    if len(got) != len(pairs):
        raise ValueError("duplicate key")
    return got


def _read_json(path, cap):
    """The JSON value of a file of at most cap bytes, else None. A key given twice makes it None."""
    try:
        with open(path, "rb") as f:
            raw = f.read(cap + 1)
        return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique) if len(raw) <= cap else None
    except (OSError, ValueError, RecursionError):
        return None


# --- child side ---------------------------------------------------------------------------------


def _pairs(argv):
    """{flag: value} when argv is exactly the three flags with usable, distinct paths, else None."""
    if type(argv) is not list or len(argv) != 6 or not all(type(a) is str for a in argv):
        return None
    pairs = dict(zip(argv[0::2], argv[1::2]))
    if set(pairs) != _FLAGS or any(not v or "\x00" in v for v in pairs.values()):
        return None
    if not pairs["--report"].endswith(".json") or not Path(pairs["--report"]).name:
        return None  # a bare share (\\host\x.json) has no file name
    if len({os.path.normcase(os.path.realpath(v)) for v in pairs.values()}) != 3:
        return None  # only the plain case: some aliases still differ here, see _publish
    return pairs


def _publish(tmp, path):
    """Give the finished temp file its name; an existing path is an OSError, never replaced. Comparing
    names cannot do this: a \\\\?\\ prefix, a share or a hard link names the ledger another way."""
    if _RENAME_REFUSES:
        os.rename(tmp, path)
    else:
        os.link(tmp, path)
        os.unlink(tmp)


def _write_report(path, end, answer):
    """The report as ASCII JSON, written whole: a new file of our own beside it, then its name.
    A guessable temp name could be the ledger."""
    body = {"end": end, "reply": answer.reply, "examples": [asdict(e) for e in answer.examples],
            "brief_hash": answer.brief_hash}
    tmp = None
    try:
        raw = json.dumps(body, ensure_ascii=True).encode("ascii")
        handle, tmp = tempfile.mkstemp(prefix="report-", suffix=".tmp", dir=Path(path).parent)
        with open(handle, "wb") as f:
            f.write(raw)
        _publish(tmp, path)
        return True
    except (OSError, ValueError, TypeError):
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass  # the parent removes the whole folder
        return False


def main(argv, *, open_core=None, propose=None, plan_model=None, now=lambda: datetime.now(timezone.utc), keep=None):
    """One turn: 0 when it was answered and reported, 1 for any other end, 2 when argv has no
    trusted report path. The end goes to the report file. Never raises. keep(request, at) runs after the
    turn and before the report; when it raises, the turn has failed."""
    pairs = _pairs(argv)
    if pairs is None:
        return 2
    try:
        end, answer = _work(pairs, open_core, propose, plan_model, now, keep)
    except Exception:  # noqa: BLE001 - the child never raises; the report says how it ended
        end, answer = "failed", Answer(None)
    return 0 if _write_report(pairs["--report"], end, answer) and end == "answered" else 1


def _work(pairs, open_core, propose, plan_model, now, keep):
    request = _read_json(pairs["--request"], REQUEST_CAP)
    if not _request_ok(request):
        return "bad_request", Answer(None)
    if not callable(propose) or not callable(plan_model):
        # Without a planner a confirmed run would wait in planning with nobody to take it on.
        return "no_model", Answer(None)
    db = Path(pairs["--db"])
    if not db.is_file():
        return "no_db", Answer(None)  # never create a ledger
    with open(db, "rb") as held:  # on Windows nobody can remove or rename the ledger while it is open
        if not os.fstat(held.fileno()).st_size:
            return "no_db", Answer(None)
        answer = _turn(open_core(db), request, propose, plan_model, now())
        if keep is not None:
            keep(request, now())
        return "answered", answer


def _pin(core, request):
    """Read the open run once, for the whole turn. Every save of this core then goes through only while
    the ledger still stands where it was read or last saved here; otherwise it raises, nothing saved."""
    memory, seqs = core.memory, {}
    read, save_new, save_at = memory.work_events, memory.append_work_run, memory.append_work_run_at

    def events(run_id):
        got = read(run_id)
        seqs[run_id] = got[-1].seq if got else 0
        return got

    memory.work_events = events
    try:
        active = core._clarify_active(request["conversation_id"], request["boot_id"])
    finally:
        memory.work_events = read
    # The run is read before its events. A cancel or pause between the two is already in the version, so
    # a save from the older run would undo it: go on only when the run still is what was read first.
    if active is not None and memory.latest_work_run(active[0].run_id) != active[0]:
        raise RuntimeError("the run moved while it was read")
    held = {"active": active, "version": None if active is None else seqs[active[0].run_id]}

    def append_run(run, *, event_kind=None, event_payload=None, prior=None):
        if held["version"] is None:  # a new run
            seq = save_new(run, event_kind=event_kind, event_payload=event_payload, prior=prior)
        else:
            seq = save_at(run, version=held["version"], event_kind=event_kind, event_payload=event_payload)
        held.update(version=seq, active=(run, clarify.state_from_dict(event_payload["clarify"])))
        return seq

    memory.append_work_run = append_run
    core._clarify_active = lambda *_: held["active"]


def _open_state(core, request):
    """(there is a clarify run, its state while it is still being clarified)."""
    # The core's own lookup, so this can never disagree with clarify_turn about which run is open.
    active = core._clarify_active(request["conversation_id"], request["boot_id"])
    if active is None:
        return False, None
    run, state = active
    return True, state if run.state.value == "clarifying" else None


def _turn(core, request, propose, plan_model, at):
    conversation_id, text = request["conversation_id"], request["text"]
    same = {"turn": request["turn"], "boot_id": request["boot_id"], "at": at}
    _pin(core, request)
    found, state = _open_state(core, request)
    if not found and request["pending"] is not None:
        # The idea waits for its first "evet" in the core's memory only: tell this core about it.
        core.clarify_turn(conversation_id, request["pending"], propose=propose, **same)
    if (state is not None and state.readback is not None
            and state.readback.brief_hash != request["seen"] and not clarify.parse_cancel(text)):
        # The child that saved this read-back died before it was shown. An "evet" to it would approve
        # an unseen brief, so show it now; a refused correction binds it to this turn.
        core.clarify_turn(conversation_id, "özet", propose=lambda *_: None, **same)
        reply = clarify.render_readback(state.brief)
    else:
        reply = core.clarify_turn(conversation_id, text, propose=propose, plan_model=plan_model, **same)
    _, state = _open_state(core, request)
    if state is None or state.readback is None:
        return Answer(reply)
    return Answer(reply, state.brief.acceptance_examples, state.readback.brief_hash)


# --- parent side --------------------------------------------------------------------------------


def _read_report(path):
    """The child's report as an Answer, or a Refusal; every field is checked (another process wrote it)."""
    if not os.path.lexists(path):
        return Refusal("child_failed", "the child ended without a report")
    got = _read_json(path, REPORT_CAP)
    bad = Refusal("bad_report", "the child's report is malformed")
    if type(got) is not dict or set(got) != {"end", "reply", "examples", "brief_hash"}:
        return bad
    if got["end"] not in ENDS:
        return bad
    if got["end"] != "answered":
        return Refusal(got["end"], "the child did not answer")
    reply, brief_hash = got["reply"], got["brief_hash"]
    if reply is not None and type(reply) is not str:
        return bad
    if brief_hash is not None and (type(brief_hash) is not str or not _HASH.fullmatch(brief_hash)):
        return bad
    try:
        examples = clarify.fill_brief(
            clarify.ProjectBrief(), {"acceptance_examples": got["examples"]}).acceptance_examples
    except ValueError:
        return bad
    if bool(examples) != (brief_hash is not None) or brief_hash is not None and not (reply or "").strip():
        return bad  # a read-back always has text and examples, and only a read-back has examples
    return Answer(reply, tuple(examples), brief_hash)


class ContractDialog:
    """The window's side of the dialog: ``turn`` runs one chat turn in its own child process.

    command is the argv prefix that ends in ``main`` with the real models; the three paths are added
    to it. work_dir takes one private directory per turn, removed when the turn ends. The user's text
    goes through a file there, never through the command line. One turn at a time. After the window
    has displayed a read-back it calls ``shown``; without that a "evet" approves nothing."""

    def __init__(self, db, work_dir, boot_id, command, *, timeout_s=TIMEOUT_S,
                 launch=owned_process.launch_owned, clock=time.monotonic, sleep=time.sleep):
        self._db, self._work_dir, self._boot, self._command = db, work_dir, boot_id, command
        self._timeout, self._launch, self._clock, self._sleep = timeout_s, launch, clock, sleep
        self._lock = threading.Lock()
        self._left = []  # private folders that were still held when their turn ended
        self._kept = {}  # conversation id -> (idea without its first "evet", brief hash last shown)
        self._offered = {}  # conversation id -> brief hash of the read-back the last answer carried

    def shown(self, conversation_id, brief_hash):
        """The window displayed the read-back of the last Answer. True, or a Refusal; never raises."""
        if (not _text_ok(conversation_id, ID_CAP) or type(brief_hash) is not str
                or not _HASH.fullmatch(brief_hash)):
            return Refusal("bad_request", "conversation id or brief hash")
        if not self._lock.acquire(blocking=False):
            return Refusal("busy", "another turn is running")
        try:
            if self._offered.get(conversation_id) != brief_hash:
                return Refusal("not_offered", "not the read-back of the last answer")
            self._kept[conversation_id] = None, brief_hash
            return True
        finally:
            self._lock.release()

    def turn(self, conversation_id, text, turn):
        """An Answer, or a Refusal; never raises on bad input. turn is the conversation's increasing
        message number: a read-back and its "evet" must come with different ones."""
        if type(self._timeout) not in (int, float) or not 0 < self._timeout <= MAX_TIMEOUT_S:
            return Refusal("bad_timeout", "timeout_s")
        if type(self._command) not in (list, tuple) or not self._command:
            return Refusal("bad_command", "command")
        request = {"conversation_id": conversation_id, "text": text, "turn": turn,
                   "boot_id": self._boot, "pending": None, "seen": None}
        if not _request_ok(request):
            return Refusal("bad_request", "conversation id, text, turn or boot id")
        if not self._lock.acquire(blocking=False):
            return Refusal("busy", "another turn is running")
        try:
            request["pending"], request["seen"] = self._kept.get(conversation_id, (None, None))
            got = self._run(request)
            if type(got) is Answer:  # after a crash the old values stay: they are what was shown
                pending = text if got.reply == clarify.CONFIRM_PROMPT else None
                seen = got.brief_hash if got.brief_hash == request["seen"] else None
                self._kept.pop(conversation_id, None)
                self._offered.pop(conversation_id, None)
                if pending is not None or seen is not None:
                    self._kept[conversation_id] = pending, seen
                if got.brief_hash is not None:
                    self._offered[conversation_id] = got.brief_hash
            return got
        except Exception as exc:  # noqa: BLE001 - only the type: the text may carry paths
            return Refusal("failed", type(exc).__name__)
        finally:
            self._lock.release()

    def _run(self, request):
        left, self._left = self._left, []
        for old in left:
            self._remove(old, tries=1)
        try:
            folder = tempfile.mkdtemp(prefix="dialog-", dir=os.fspath(self._work_dir))
        except (OSError, TypeError, ValueError):
            return Refusal("no_work_dir", "work_dir")
        try:
            return self._child(request, Path(folder))
        finally:
            self._remove(folder)

    def _child(self, request, folder):
        ask, report = folder / "request.json", folder / "report.json"
        ask.write_bytes(json.dumps(request, ensure_ascii=True).encode("ascii"))
        deadline = self._clock() + self._timeout
        try:
            proc = self._launch([*self._command, "--db", os.fspath(self._db), "--request", str(ask),
                                 "--report", str(report)])
        except Exception as exc:  # noqa: BLE001 - any start failure is one refusal
            return Refusal("spawn_failed", type(exc).__name__)
        late = False
        try:
            while proc.alive():
                if self._clock() >= deadline:
                    late = True
                    break
                self._sleep(_POLL_S)
        finally:
            proc.close()  # closing the job object kills the child and all it started
        got = _read_report(report)  # also when late: the turn may have been saved and reported
        if late and type(got) is Refusal and got.code == "child_failed":
            return Refusal("timeout", "the child was stopped")
        return got

    def _remove(self, folder, tries=40):
        """The folder holds the user's text. A child just killed can hold a file for a moment; one
        still held after that is tried again at the next turn."""
        for _ in range(tries):
            shutil.rmtree(folder, ignore_errors=True)
            if not os.path.lexists(folder):
                return
            self._sleep(_POLL_S)
        self._left.append(folder)
