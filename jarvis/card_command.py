"""The brain's one-command request: a file box between its tool process and the service, and the card that decides.

make_client() is the tool process's side: it leaves one ask in the box folder and waits for the answer file. Broker is
the service's side: it turns one ask at a time into a card and runs the command once, only after that card was approved
on the PC. A card for every command; there is no way to run one without it. Both sides get every path and every working
piece (guard, runner, process start, screen, clocks, randomness) from the caller. This module starts nothing itself.

What was approved is what runs: the card shows the whole command, the grant is bound to the digest of command, shell,
folder and environment, and an ask that changed or went away after the card was shown does not run. A grant is written
to the ledger before the command starts and is good for one start. Output reaches the brain only when it is whole, holds
only characters of a closed list and every screen passes every reading of it.

What a dead process leaves: a start mark lies in the box from before the start until the answer is out, so an ask found
at the next service start says "restarted" only when nothing was started. An answer found then stays for as long as its
client may still wait. An ask names the process that made it, and its card ends when that process is gone. A client that
cannot remove its ask when it gives up leaves an empty take-back file next to it: that ask counts as gone.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass

from jarvis import card_grant, card_grant_store

KIND = "command"  # the card kind; the tap check does not know it, so it takes PC taps only
APPROVE_S = 240.0  # from the card to the last moment a tap still counts
RUN_S = 120
CLIENT_WAIT_S = APPROVE_S + RUN_S + 30.0  # below the brain's turn limit (600 s)
POLL_S = 0.25
GRANT_S = 60.0
OUT_CAP = 12 * 1024  # bytes per stream: both fit into one tool answer
MAX_ASK = 64 * 1024
MAX_ANSWER = 256 * 1024
# Why nothing came back, as the brain sees it. Closed: anything else is "not_run" or "no_answer".
CODES = frozenset((
    "bad_command", "bad_shell", "bad_workdir", "bad_roots", "needs_admin", "cwd_link", "cwd_forbidden", "unparseable",
    "forbidden", "no_system_dir", "failed", "bad_request", "not_showable", "too_long", "busy", "rejected", "expired",
    "withdrawn", "changed", "restarted", "not_run", "unknown_outcome"))

_REF = r"cmd-[0-9a-f]{32}"
_ASK_NAME = re.compile(rf"({_REF})\.ask\.json")
_LITTER = re.compile(rf"{_REF}\.(?:(?:ask|out)\.part|gone)")
_OUT_NAME = re.compile(rf"{_REF}\.out\.json")
_ROW = re.compile(rf"{KIND} ({_REF})\n")
_MARK_NAME = re.compile(rf"({_REF})\.run")  # the start mark
_ASK_KEYS = frozenset(("v", "id", "command", "shell", "folder", "pid", "born"))
_ANSWER_KEYS = frozenset(("v", "id", "status", "text"))
# What the card shows exactly as it runs: no tab, control, invisible, right-to-left or combining character.
_PLAIN = re.compile("[ -~\u00a1-\u00ac\u00ae-\u017f]*")
# Labels Windows prints a secret behind that the screen does not know, as _plain() writes them, without blanks and case.
_LABELS = ("keycontent", "anahtaricerigi", "parola")
# A label word with its ending, in text as _plain() writes it. "ifre" is sifre also where the code page has no s-cedilla.
# "pin" is in many words (spin, mapping), so it has to start a word or a capital (UserPIN, SIMPin); the long labels count
# inside a word too (PGPASSWORD).
_GAP = r"[\W_]{0,8}"
_LABEL = (r"(?:(?i:(?:pass(?:wd|GAP(?:word|phrase))|pwd|parola|ifre|secret|token|(?:api|access)GAPkey|keyGAP(?:content|material)"
          r"|anahtar|kimlikGAPbilgi|connectionGAPstring)['\u2019\w]{0,40}(?:[-.\[]\w{1,40}\]?){0,4})"
          r"|(?:(?<![^\W\d_])|(?<=[a-z])(?=P)|(?=Pin))"
          r"(?i:pin(?:GAP(?:code|kod|no|num)\w{0,40}|\s?['\u2019\d_]\w{0,40}|s|i(?:m|niz)?)?))").replace("GAP", _GAP)
# A secret behind its label: any run of characters that are no letter and no digit, but not one plain blank alone, then a
# value; behind the common signs the value may be signs too. A false hit costs one output.
_SECRET = re.compile(
    _LABEL + r"(?:\s?\([^()\r\n]{0,40}\))?"
    r"(?:[^\w:=\r\n]{0,80}[:=>|]\s*\S|[\"'`\])>*#]{0,8}(?:\s\s+|[\t\r\n])\S"
    r"|(?! [^\W_])[\W_]++\w)")
# A label in the head of a table: there "pin" may have any ending (PINValue), only pinned and ping are no label.
_HEAD = re.compile(_LABEL + r"(?i:(?!ned|g(?!\w)))")
# The ending of a file's name is no value (spin.exe, token.py); what comes behind it may be one.
_FILE = re.compile(
    r"(?<=\w)\.(?i:exe|dll|sys|msi|lnk|py|pyc|pyi|js|ts|cs|cpp|java|go|rs|php|rb|sh|ps1|psm1|bat|cmd|vbs|txt|log|md|csv|json|xml|ya?ml"
    r"|toml|ini|cfg|conf|html?|css|sql|db|pdf|docx?|xlsx?|pptx?|png|jpe?g|svg|zip)(?!\w)")
# The only three lines with "token" in them that name no secret (the owner's choice): one switch and two file names, each
# the whole line and in ASCII letters, before _plain() folds any other letter onto them. _harmless() says when they count.
_HARMLESS = re.compile(r"(?ai:detokenize) *: *(?:True|False)|token\.(?:pyd|psd1)")
# Every character the output may hold: ASCII, the Turkish letters, box drawing and a few signs. Closed on purpose: any
# other one can hide a key, look like another letter or show nothing, so it withholds the whole output.
_KNOWN = "\t\r\n -~çğıöşüÇĞİÖŞÜâîûÂÎÛ\u2500-\u257f€₺£§°±×÷·•…–—‘’“”«»"
_TEXT = re.compile(f"[{_KNOWN}]*")
_OTHER = re.compile(f"[^{_KNOWN}]")
_ASCII = str.maketrans("İıçğöşüâîûÇĞÖŞÜÂÎÛ", "iicgosuaiucgosuaiu")


@dataclass(frozen=True)
class Refused:
    code: str


@dataclass(frozen=True)
class Answer:
    text: str


@dataclass(frozen=True)
class Outcome:
    done: bool  # the command ran and ended
    line: str  # what the owner is told


def _encode(record):
    return json.dumps(record, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode("ascii")


def _parse(data, keys, ref):
    """The record in data when it is exactly what _encode writes for ref, else None."""
    try:
        record = json.loads(data)
        if type(record) is not dict or record.keys() != keys or type(record["v"]) is not int or record["v"] != 1:
            return None
        if any(type(value) is not str for key, value in record.items() if key != "v") or record["id"] != ref:
            return None
        return record if _encode(record) == data else None  # no repeated key, no second spelling
    except (ValueError, RecursionError):
        return None


def _read(path, cap):
    """The file's bytes, None when it is not there; b"" when it is too big."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(cap + 1)
    except FileNotFoundError:
        return None
    return b"" if len(data) > cap else data


def _drop(path):
    """True when the file is gone."""
    try:
        os.unlink(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False  # litter: the service clears the box when it starts
    return True


def _publish(box, stem, data):
    """True once <stem>.json is there whole; never over a file that is there."""
    part = os.path.join(box, stem + ".part")
    try:
        with open(part, "xb") as fh:
            fh.write(data)
        os.link(part, os.path.join(box, stem + ".json"))
    except OSError:
        return False
    finally:
        _drop(part)
    return True


def _take_back(box, ref):
    """Say that an ask whose file could not be removed is withdrawn."""
    try:
        with open(os.path.join(box, ref + ".gone"), "xb"):
            pass
    except OSError:
        pass  # nothing more can be done: the card still ends with its time or with this process


def born_of(pid):
    """When the running process pid was created, as digits; "" when it is gone or that cannot be told."""
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes, k32.OpenProcess.restype = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD], wintypes.HANDLE
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(ctypes.c_uint64)] * 4
        k32.GetProcessTimes.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(0x1000 | 0x00100000, False, pid)  # QUERY_LIMITED_INFORMATION, SYNCHRONIZE
        if not handle:
            return ""
        try:
            times = [ctypes.c_uint64() for _ in range(4)]
            if k32.WaitForSingleObject(handle, 0) != 0x102:  # WAIT_TIMEOUT: it still runs
                return ""
            return str(times[0].value) if k32.GetProcessTimes(handle, *map(ctypes.byref, times)) else ""
        finally:
            k32.CloseHandle(handle)
    except Exception:  # noqa: BLE001 - it cannot be told
        return ""


def alive(pid, born):
    """True only when the process an ask names (both as the ask writes them) certainly still runs."""
    if type(pid) is not str or re.fullmatch("[0-9]{1,10}", pid) is None or not 1 <= int(pid) <= 0xFFFFFFFF:
        return False  # Windows would cut a longer number down to that of another process
    return born != "" and born_of(int(pid)) == born


def make_client(box, *, clock=time.monotonic, sleep=time.sleep, random_bytes=os.urandom):
    """ask(command, shell, folder) -> Answer | Refused over the box folder. It waits for the card; never raises."""
    def ask(command, shell, folder):
        try:
            return _ask(box, command, shell, folder, clock, sleep, random_bytes)
        except Exception:  # noqa: BLE001 - fail closed: no ask was left, so nothing starts
            return Refused("failed")
    return ask


def _arrived(path):
    try:
        return _read(path, MAX_ANSWER)
    except PermissionError:
        return None  # held by someone for a moment: look again


def _ask(box, command, shell, folder, clock, sleep, random_bytes):
    ref = "cmd-" + random_bytes(16).hex()
    data = _encode({"v": 1, "id": ref, "command": command, "shell": shell, "folder": folder,
                    "pid": str(os.getpid()), "born": born_of(os.getpid())})
    if len(data) > MAX_ASK:
        return Refused("too_long")
    if not os.path.isdir(box):
        return Refused("command_off")  # no service made it: nobody would answer
    if not _publish(box, ref + ".ask", data):
        return Refused("failed")
    out = os.path.join(box, ref + ".out.json")
    try:
        until = clock() + CLIENT_WAIT_S
        while (got := _arrived(out)) is None:
            if clock() >= until:
                return Refused("no_answer")
            sleep(POLL_S)
        record = _parse(got, _ANSWER_KEYS, ref)
        if record is not None:
            record["text"].encode("utf-8")  # half a letter is no text: this raises
    except Exception:  # noqa: BLE001 - the ask was out: its command may have run
        return Refused("no_answer")
    finally:
        if not _drop(os.path.join(box, ref + ".ask.json")):  # withdrawn: an approval after this runs nothing
            _take_back(box, ref)
        _drop(out)
    if record is None:
        return Refused("no_answer")  # what stands there cannot be read: the command may have run
    if record["status"] == "done":
        return Answer(record["text"])
    return Refused(record["status"] if record["status"] in CODES else "no_answer")


def ref_of(text):
    """The ask a card row's text belongs to, None for every other row."""
    found = _ROW.match(text) if type(text) is str else None
    return found[1] if found else None


def card_text(card):
    """The card's words. The command comes last and whole, so it cannot pass a line of its own off as ours."""
    text = card["text"]
    return (f"JARVIS bu komutu bilgisayarda bir kez çalıştırmak istiyor.\nKabuk: {card['shell']}\n"
            f"Klasör: {card['folder']}\nKomut ({len(text)} karakter):\n{text}")


def _plain(text):
    """text without the accents of the Turkish letters or the dots of the Turkish i; its case stays."""
    return text.translate(_ASCII)


def _headed(plain):
    """True when a label stands in the head of a table: the line above one that starts with --- or holds only dash groups
    of any length. Above such dash groups a wrapped head may have three lines."""
    head, blank = [], False
    for line in map(str.strip, plain.split("\n")):
        if not line:
            blank = True
            continue
        groups = not line.replace("-", "").strip()
        if (groups or line.startswith("---")) and any(map(_HEAD.search, head if groups else head[-1:])):
            return True
        head, blank = ([] if blank else head[-2:]) + [line], False
    return False


def _labelled(text):
    """True when a secret stands behind its label, or a label in the head of a table, in this one reading."""
    plain = _plain(text)
    if any(label in "".join(plain.casefold().split()) for label in _LABELS):
        return True
    plain = _FILE.sub("", plain)
    return _SECRET.search(plain) is not None or _headed(plain)


def _harmless(said, marked):
    """True when the output is _HARMLESS lines and blank ones and nothing else, in the text and in the other reading.

    Any other line withholds it: it may be a value under a word that no list here knows. So do words in both streams.
    """
    if all(map(str.strip, said)):
        return False
    lines = [line.strip(" \t\r") for part in (*said, *marked) for line in part.split("\n")]
    return all(not line or _HARMLESS.fullmatch(line) for line in lines)


def _readings(said, marked):
    """Every way the two streams can be read; each screen has to pass each of them.

    Each stream alone and both in either order (a key may cross them, and either may have come first), on lines of their
    own and with nothing between them, with the lines as they are and put together. The same for the runner's other
    reading of the bytes, where a letter of the console's code page can hide a key: with its marks, and without every
    character that is not known.
    """
    found = []
    for out, err in (said, marked, [_OTHER.sub("", part) for part in marked]):
        for text in (out, err, f"{out}\n{err}", f"{err}\n{out}", out + err, err + out):
            found += text, "".join(line.strip() for line in text.splitlines())
    return list(dict.fromkeys(found))


class _Job:
    """One ask from its card to its answer. state: asked -> running -> ended, or asked -> ended."""

    def __init__(self, ref, data, card, until, asker):
        self.ref, self.data, self.card, self.until, self.asker = ref, data, card, until, asker
        self.state, self.card_id = "asked", None
        self.gone = False  # the ask or its asker went away just before the start


class _Child:
    """A started process whose kill_tree the runner and close() may both call."""

    def __init__(self, child):
        self._child, self._lock = child, threading.Lock()
        self.stdout, self.stderr, self.wait = child.stdout, child.stderr, child.wait

    def kill_tree(self):
        with self._lock:
            return self._child.kill_tree()


class Broker:
    """The service's side. poll() on its own thread, seen() for every card row, approve() as the card's action."""

    def __init__(self, box, ledger, roots, *, card, run, spawn, screen, alive, wall, clock, random_bytes):
        self._box, self._ledger, self._roots = box, ledger, roots
        self._card, self._run, self._spawn, self._screen = card, run, spawn, screen
        self._alive = alive
        self._wall, self._clock, self._random_bytes = wall, clock, random_bytes
        self._lock = threading.Lock()  # guards what follows; no callback but the process start runs under it
        self._job = self._child = None
        self._done = set()  # answered asks: one whose file could not be removed is not asked again
        self._ready = self._closed = False
        self._kept, self._kept_until = [], 0.0  # answers of an earlier run that a client may still read

    def poll(self, create, ended=None):
        """One round: answer what waits, put at most one ask on a card through create(kind, text, ref, hash).

        ended(card_id) is called for a card whose ask ended without a tap: the caller closes it on the screen."""
        try:
            self._poll(create, ended)
        except Exception:  # noqa: BLE001 - nothing ran; the next round looks again
            pass

    def _poll(self, create, ended):
        with self._lock:
            job = self._job
        if job is not None and job.state == "asked":
            status = "expired" if self._clock() >= job.until else ""
            if not status and (not self._asks(job.asker) or self._gone(job.ref)):
                status = "withdrawn"
            if status:
                self._end(job, status, ended)
        if not self._ready:
            os.makedirs(self._box, exist_ok=True)
        names = sorted(os.listdir(self._box))
        if not self._ready:  # whatever lies here belongs to an earlier run of the service
            self._left(names)
            self._ready = True
            return
        if self._kept and self._clock() >= self._kept_until:
            self._kept = [name for name in self._kept if not _drop(os.path.join(self._box, name))]
        for found in filter(None, map(_ASK_NAME.fullmatch, names)):
            try:
                self._take(found[1], create, ended)
            except Exception:  # noqa: BLE001 - this ask cannot be read or shown; the others still can
                continue

    def _left(self, names):
        """Answer the asks of an earlier run. One with a start mark may have run; one without it did not start."""
        for name in filter(_LITTER.fullmatch, names):
            _drop(os.path.join(self._box, name))
        self._kept, self._kept_until = list(filter(_OUT_NAME.fullmatch, names)), self._clock() + CLIENT_WAIT_S
        asked = {found[1] for found in map(_ASK_NAME.fullmatch, names) if found}
        started = {found[1] for found in map(_MARK_NAME.fullmatch, names) if found}
        for ref in sorted(asked):
            self._answer(ref, "unknown_outcome" if ref in started else "restarted")
        for ref in started - asked:
            _drop(self._mark(ref))

    def _gone(self, ref):
        """True only when the ask is certainly gone or taken back: nobody reads an answer to it. In doubt it is there."""
        try:
            return self._ask_of(ref) is None
        except Exception:
            return False

    def _asks(self, asker):
        """True only when the process that asked certainly still waits."""
        try:
            return self._alive(*asker) is True
        except Exception:  # noqa: BLE001 - it cannot be told: the ask counts as withdrawn
            return False

    def _mark(self, ref):
        return os.path.join(self._box, ref + ".run")

    def _claim(self, ref):
        """Write the start mark in one step, before the start. The status that forbids the start, "" when it is ours."""
        try:
            with open(self._mark(ref), "xb"):
                return ""
        except FileExistsError:
            return "unknown_outcome"  # someone started it before
        except OSError:
            return "not_run"

    def _take(self, ref, create, ended):
        with self._lock:
            job = self._job
            if self._closed or ref in self._done or (job is not None and job.ref == ref):
                return
        data = self._ask_of(ref)
        if data is None:
            return  # withdrawn
        ask = _parse(data, _ASK_KEYS, ref)
        if ask is None:
            return self._answer(ref, "bad_request")
        if not self._asks((ask["pid"], ask["born"])):
            return self._answer(ref, "withdrawn")
        if job is not None:
            return self._answer(ref, "busy")
        if not _PLAIN.fullmatch(ask["command"]):
            return self._answer(ref, "not_showable")
        try:
            card = self._card(ask["command"], ask["shell"], ask["folder"], self._roots)
        except Exception:
            return self._answer(ref, "not_run")
        if type(card) is not dict:
            code = getattr(card, "refused_reason", None)
            return self._answer(ref, code if type(code) is str and code in CODES else "not_run")
        if not _PLAIN.fullmatch(card["folder"]):
            return self._answer(ref, "not_showable")
        job = _Job(ref, data, card, self._clock() + APPROVE_S, (ask["pid"], ask["born"]))
        with self._lock:
            self._job = job  # before the card: its tap can come at once
        try:
            got = create(KIND, card_text(card), ref, card["digest"])
            status = "" if got.verdict == "created" else "too_long" if got.reason == "text too long to show" else "not_run"
        except Exception:
            status = "not_run"
        if status:  # its row may be out already
            self._end(job, status, ended)

    def _end(self, job, status, ended):
        """End a card nobody tapped, and have a row that is out closed on the screen."""
        if self._finish(job, "asked", status) and ended is not None and job.card_id is not None:
            ended(job.card_id)

    def seen(self, ref, card_id, state):
        """A card row of ref went out: the first gives the card's id, a last one without approval ends the ask."""
        with self._lock:
            job = self._job
            if job is None or job.ref != ref:
                return
            if state == "PENDING":
                job.card_id = card_id
                return
        if state != "APPROVED":  # that row comes after the run, which has answered already
            self._finish(job, "asked", {"REJECTED": "rejected", "EXPIRED": "expired"}.get(state, "not_run"))

    def approve(self, ref, digest):
        """The approved card's action: run its command once, on the caller's thread. Never raises."""
        with self._lock:
            job = self._job
            if (self._closed or job is None or job.ref != ref or job.card["digest"] != digest or job.state != "asked"
                    or job.card_id is None or self._clock() >= job.until):
                return Outcome(False, "Komut çalıştırılmadı: bu onayın süresi geçmiş ya da istek artık yok.")
            job.state = "running"  # from here no second tap, expiry or rejection can take it
        status, text = "not_run", ""
        try:
            data = self._ask_of(ref)
            if data != job.data:
                status = "withdrawn" if data is None else "changed"
            elif not self._asks(job.asker):
                status = "withdrawn"
            elif (grant := self._grant(job)) is not None:
                status = self._claim(ref)
                if not status:
                    status = "unknown_outcome"  # until the runner says otherwise
                    status, text = self._start(job, grant)
        except Exception:  # noqa: BLE001 - status says how far it came
            pass
        self._finish(job, "running", status, text)
        if status == "done":
            return Outcome(True, "Komut çalıştı ve bitti.")
        if status == "unknown_outcome":
            return Outcome(False, "Komut başlamış olabilir; sonucu bilinmiyor, yeniden çalıştırılmadı.")
        return Outcome(False, f"Komut çalıştırılmadı: {status}.")

    def _grant(self, job):
        """The Issued grant for job's card once it is on disk, else None."""
        book = card_grant_store.load(self._ledger)
        now = self._wall()
        made = card_grant.issue(job.card_id, job.card["digest"], card_grant.APPROVED, now + GRANT_S, now,
                                self._random_bytes(32), book=book)
        if type(made) is not card_grant.Issued or self._commit(made.record) is not True:
            return None
        return made

    def _commit(self, record):
        return card_grant_store.commit(self._ledger, record)

    def _start(self, job, made):
        """(status, text) of the one run."""
        def spawn(*args, **kw):  # writing the grant takes time: the ask or its asker may have gone meanwhile
            if self._ask_of(job.ref) != job.data or not self._asks(job.asker):
                job.gone = True
                raise OSError("ask gone")
            return self._own(*args, **kw)
        card = job.card
        out = self._run(card["text"], card["shell"], card["folder"], self._roots, made.grant.grant_id, made.book,
                        self._wall, commit=self._commit, timeout_s=RUN_S, out_cap=OUT_CAP, spawn=spawn)
        if out.status in ("refused", "card_required"):
            return ("changed" if out.reason == "action_changed" else "not_run"), ""
        with self._lock:
            closed, self._child = self._closed, None
        if job.gone:
            return "withdrawn", ""
        if out.status != "done" or closed:  # close() ends the process, which then looks like a normal end
            return "unknown_outcome", ""
        self._commit(out.records[1])  # the grant is spent either way; without this line its outcome reads unknown
        return "done", self._release(out.result)

    def _own(self, *args, **kw):
        with self._lock:
            if self._closed:
                raise OSError("closing")
            self._child = _Child(self._spawn(*args, **kw))
            return self._child

    def _release(self, result):
        """The output as the brain may read it: whole, plain text and passed by the screen, or withheld."""
        try:
            text = self._whole(result)
        except Exception:  # noqa: BLE001 - a screen that fails lets nothing through
            text = None
        if text is not None:
            return text
        size = sum(len(said.encode("utf-8", "replace")) for said in (result.stdout, result.stderr))
        return (f"exit code {result.exit_code}\n[output withheld ({size} bytes read): it was cut, is not plain text or "
                "did not pass the privacy screen]")

    def _whole(self, result):
        """The output's text when nothing of it is hidden, broken or refused, else None."""
        said = (result.stdout, result.stderr)
        if result.truncated or not {"utf-8", "oem"}.issuperset(result.decoded_as):
            return None
        if not all(map(_TEXT.fullmatch, said)):
            return None
        marked = [other or part for other, part in zip(result.marked, said)]
        shown = "exit code {}\n[stdout]\n{}\n[stderr]\n{}".format(result.exit_code, *said)
        if not self._passes(shown):
            return None
        for text in _readings(said, marked):  # without the headings
            if _labelled(text) and not _harmless(said, marked) or not self._passes(text):
                return None
        return shown

    def _passes(self, text):
        passed, reason = self._screen(text)
        return passed is True and type(reason) is str and not reason

    def _ask_of(self, ref):
        """The ask's bytes, None when it is not there or was taken back."""
        data = _read(os.path.join(self._box, ref + ".ask.json"), MAX_ASK)
        return data if _read(os.path.join(self._box, ref + ".gone"), 0) is None else None

    def _finish(self, job, state, status, text=""):
        """End job with this answer if it is still in state; True when this call ended it."""
        with self._lock:
            if job.state != state:
                return False
            job.state, self._job = "ended", None
        self._answer(job.ref, status, text)
        return True

    def _answer(self, ref, status, text=""):
        with self._lock:
            self._done.add(ref)
        sent = _publish(self._box, ref + ".out", _encode({"v": 1, "id": ref, "status": status, "text": text}))
        if not sent and not os.path.isfile(os.path.join(self._box, ref + ".out.json")):
            return  # no answer is out: ask and mark stay, so the next start of the service can tell what happened
        if _drop(os.path.join(self._box, ref + ".ask.json")):
            _drop(os.path.join(self._box, ref + ".gone"))
            _drop(self._mark(ref))  # last: an ask that stays keeps its mark

    def close(self):
        """Nothing starts after this; a running command is ended with its whole process tree."""
        with self._lock:
            self._closed, child = True, self._child
        if child is not None:
            child.kill_tree()
