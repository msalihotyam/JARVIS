"""FACEPORT1: the data contract between the PC window and the conversation service.

Pure: entries and status are plain mappings, the result is frozen data. No Qt, no talk_*,
no I/O. Nothing in the running app imports this module; it grants nothing. Builtins plus
the pure pane cleaners (FACEPORTGAP3), because the FACESHELL1 static test caps what any
jarvis/face module may import.
"""
from __future__ import annotations

from jarvis.face import pane_values


def _wire_safe(value):
    """A cleaned pane value with every float as round() int and no lone surrogate (category Cs) in any
    string: the wire carries no floats and encodes UTF-8 (FACEPORTGAP3CFIX, FACEPORTGAP3CFIX2)."""
    if type(value) is dict:
        return {key: _wire_safe(item) for key, item in value.items()}
    if type(value) is list:
        return [_wire_safe(item) for item in value]
    if type(value) is str:
        return value if _encodes(value) else "".join(ch for ch in value if not 0xD800 <= ord(ch) <= 0xDFFF)
    return round(value) if type(value) is float else value  # bool and int pass as they are


def _encodes(text):
    """True unless text holds a lone surrogate (category Cs), the only str UTF-8 refuses; one C-speed pass."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _has_surrogate(value):
    if type(value) is dict:
        return any(_has_surrogate(item) for item in value.values())
    if type(value) is list:
        return any(_has_surrogate(item) for item in value)
    return type(value) is str and not _encodes(value)


def _floatless(value):
    if type(value) is dict:
        return all(_floatless(item) for item in value.values())
    if type(value) is list:
        return all(_floatless(item) for item in value)
    return type(value) is not float


# wire reaches the pane checks through port (FACEPORTGAP3): pane-canonical and float free, the form present() builds
def is_canonical_board(value) -> bool:
    return pane_values.is_canonical_board(value) and _floatless(value)


def is_canonical_remaining(value) -> bool:
    return pane_values.is_canonical_remaining(value) and _floatless(value)


def is_canonical_topics(value) -> bool:
    return pane_values.is_canonical_topics(value) and _floatless(value)


_JOB_STATES = frozenset({"sürüyor", "zamanlanmış", "durduruluyor", "durduruldu", "durdurulamadı", "bitti", "başarısız", "Sonuç bilinmiyor",
                         "sırada"})
_JOB_KEYS = frozenset({"id", "kind", "title", "state", "stoppable", "parent"})
MAX_GO_CHARS = 300  # VXMARK1: the question before a real run
JOB_RUNNING_CAP = 200  # FACEJOBS1: the service shows at most this many running jobs and counts the rest as skipped


def _job_id_ok(value) -> bool:
    """The JOBREG1 id rule: [A-Za-z0-9][A-Za-z0-9_.:-]{0,63}."""
    return (type(value) is str and 0 < len(value) <= 64 and set(value) <= _TOPIC_CHARS
            and value[0] in _ID_CHARS - {"_", ".", "-"})


def _job_item_ok(item) -> bool:
    if type(item) is not dict or type(item.get("state")) is not str:
        return False
    keys = set(item)
    if keys != _JOB_KEYS and not (item["state"] == "durdurulamadı" and keys == _JOB_KEYS | {"reason"}) \
            and not (item["state"] == "sırada" and keys == _JOB_KEYS | {"go"}):  # VXMARK1: waits for his click
        return False
    if "go" in item and not (type(item["go"]) is str and 0 < len(item["go"]) <= MAX_GO_CHARS):
        return False
    return (_job_id_ok(item["id"]) and type(item["kind"]) is str and 0 < len(item["kind"]) <= 32
            and type(item["title"]) is str and len(item["title"]) <= 120 and item["state"] in _JOB_STATES
            and type(item["stoppable"]) is bool and (item["parent"] is None or _job_id_ok(item["parent"]))
            and ("reason" not in item or (type(item["reason"]) is str and len(item["reason"]) <= 80)))


def is_canonical_jobs(value) -> bool:
    """FACEJOBS1: None (no job source) or JOBVIEW1 output as is: skipped, running, done.

    AC2VIEW1: and optionally queued; a waiting row ("sırada") is only there, and only waiting rows are."""
    if value is None:
        return True
    if type(value) is not dict or set(value) - {"queued"} != {"skipped", "running", "done"}:
        return False
    skipped, running, done, queued = value["skipped"], value["running"], value["done"], value.get("queued", [])
    return (type(skipped) is int and 0 <= skipped <= MAX_SIZE and type(running) is list and len(running) <= JOB_RUNNING_CAP
            and type(done) is list and len(done) <= 20 and all(_job_item_ok(i) and i["state"] != "sırada" for i in running + done)
            and type(queued) is list and len(queued) <= JOB_RUNNING_CAP
            and all(_job_item_ok(i) and i["state"] == "sırada" for i in queued))


JOB_DETAIL_CAP = 8  # AC3PORT1: detail rows in one view
_DETAIL_TEXTS = {"step": 120, "next": 120, "blocked": 120, "preview": 600}
_DETAIL_KEYS = frozenset({"id", "done", "total", "at", "openable", *_DETAIL_TEXTS})


def _job_ids(jobs) -> set:
    """Ids of the rows of a canonical jobs value; None has none."""
    return {item["id"] for item in jobs["running"] + jobs["done"] + jobs.get("queued", [])} if jobs else set()


def _detail_row(row, known):
    """Display copy of one job_detail row whose job id is in `known`, else None. Never raises."""
    if not (_plain(row) and set(row) == _DETAIL_KEYS):
        return None
    if not (type(row["id"]) is str and row["id"] in known):
        return None
    if not all(type(row[key]) is str and len(row[key]) <= cap for key, cap in _DETAIL_TEXTS.items()):
        return None
    done, total = row["done"], row["total"]
    if not (type(done) is int and type(total) is int and 0 <= done <= total <= 999):
        return None
    if not (pane_values._at(row["at"]) and row["at"][19:] == "+00:00"):
        return None
    if type(row["openable"]) is not bool:
        return None
    return {**row, **{key: clean(row[key], cap, newlines=False) for key, cap in _DETAIL_TEXTS.items()}}


def _job_detail(value, jobs) -> tuple:
    """present()'s job_detail: the good rows for the jobs shown, one per job; the rest is dropped and counted."""
    if value is None:
        return ()
    if not (type(value) is list or type(value) is tuple) or len(value) > JOB_DETAIL_CAP:
        DROPPED["job_detail"] += 1
        return ()
    known, rows = _job_ids(jobs), []
    for given in value:
        row = _detail_row(given, known)
        if row is None:
            DROPPED["job_detail"] += 1
            continue
        known.discard(row["id"])
        rows.append(row)
    return tuple(rows)


def is_canonical_job_detail(value, jobs) -> bool:
    """AC3PORT1: present()'s job_detail as is, () = none; every row belongs to its own row of `jobs`."""
    try:
        if type(value) is not tuple or len(value) > JOB_DETAIL_CAP:
            return False
        known = _job_ids(jobs)
        for given in value:
            row = _detail_row(given, known)
            if row is None or row != given:
                return False
            known.discard(row["id"])
        return True
    except Exception:
        return False


SPEECH_STATES = ("running", "done", "stopped", "expired", "engine_error", "too_large")  # the speaker statuses


def is_canonical_speech(value) -> bool:
    """SPEAKPORT1: None, or {job: 32 hex, state, ready: 0..255, error: None or a clean str of 1..40}."""
    if value is None:
        return True
    if type(value) is not dict or set(value) != {"job", "state", "ready", "error"}:
        return False
    job, error = value["job"], value["error"]
    return (type(job) is str and len(job) == 32 and all(c in "0123456789abcdef" for c in job)
            and type(value["state"]) is str and value["state"] in SPEECH_STATES
            and type(value["ready"]) is int and 0 <= value["ready"] <= 255
            and (error is None or (type(error) is str and 0 < len(error) <= 40 and clean(error, 40, newlines=False) == error)))


RING_STATES = ("idle", "listening", "understanding", "thinking", "speaking", "needs_you")
MODES = ("sesli", "yazili")
WINDOW_ROWS = {"ring": 0, "small": 30, "large": 200, "reader": 30, "full": 200}
LINK_STATES = ("ok", "unreachable", "unknown")
ORIGINS = ("local", "remote")
CHOICES = ("approve", "reject")
BUTTONS = (("approve", "Onayla"), ("reject", "Reddet"))
WHO = {"salih": "Salih", "jarvis": "JARVIS", "system": "Sistem"}
KINDS = ("text", "voice", "image", "file", "transcript", "approval_card")
CHIP_KINDS = ("txt", "md", "csv", "json", "xlsx", "docx", "png", "jpg", "pdf", "webp")
CHIP_ORIGINS = ("", "pc", "phone")  # FACEPORTGAP4B: "" = no attachment behind the chip
PHONE_STATES = ("", "sending", "sent", "failed")
# XLSXLABEL1: whether a made workbook was read back; "" = nobody knows. The brain's "unknown" is never put on a chip:
# an older window refuses a chip with a field it does not have, so only a value that says something is sent.
CHIP_STATES = ("", "verified", "unverified")
UNSUPPORTED = "desteklenmeyen"
MAX_SEND_CHARS = 4000
MAX_TEXT_CHARS = 4000
MAX_LABEL_CHARS = 128
MAX_PATH_CHARS = 32767
MAX_SIZE = 2**53
TRANSCRIPT_STATES = ("pending", "done", "failed")
MAX_TRANSCRIPTS = 8
MAX_TRANSCRIPT_CHARS = 32000
MAX_REASON_CHARS = 32
_HEX = "0123456789abcdef"
_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")
COMMANDS = {
    "send_text": ("text",),
    "talk_start": (),
    "talk_stop": (),
    "attach_file": ("path",),
    "attach_screenshot": (),
    "set_mode": ("mode",),
    "card_tap": ("card_id", "choice"),
    "resize": ("size",),
    "talk_cancel": (),
    "send_to_phone": ("entry_id",),
    "pair_code": (),
    "transcript_clear": ("blob_id",),
    "topic_open": ("topic_id",),
    "recap": (),
    "attach_blob": ("blob_id",),
    "detach": ("attachment_id",),
    "attachment_to_phone": ("attachment_id",),
    "stop_job": ("job_id",),  # FACEJOBS1: view class, local and remote; no confirmation, no card
    "speak_request": ("entry_id",),  # SPEAKPORT1: view class, local and remote; the requesting device only
    "speak_stop": (),
    "conveyor_control": ("action", "slice", "n"),  # FACECONVCTL1: view class, local and remote
    "show_older": (),  # FACECILA4C: view class, local and remote; pages the requesting device only
    "show_newest": (),
    "remaining_add": ("proposal_id",),  # REMAININGADD1: view class, local and remote
    "remaining_remove": ("item_id",),
    "output_get": ("entry_id", "index", "job"),  # CHATFILEGATE1: view class, local and remote; no path, no name
    "remaining_start": ("item_id",),  # AC2VIEW1: Başlat, this PC only; never in net_server.REMOTE_COMMANDS
    "work_go": ("job_id",),  # VXMARK1: Gerçekten çalıştır, this PC only; never in net_server.REMOTE_COMMANDS
    "phone_approve_on": (),  # PHONETOGGLESW1: the phone-approve switch, this PC only; never in REMOTE_COMMANDS
    "phone_approve_off": (),
    "brain_choice": ("family", "effort"),  # BRAINPICK3A: "" effort = the CLI's own default; HOSTPACK2: from a paired remote window too
    "alert_seen": ("alert_id",),  # E3PORT1: "Gördüm" for the alert the view shows; not in REMOTE_COMMANDS yet
    "view_open": ("entry_id", "index"),  # E2WIRE1: show a reply's file as the card; this PC only, never in REMOTE_COMMANDS
    "view_close": (),  # E2WIRE1: likewise
}
OPTIONAL = {"send_text": ("send_id",)}  # NITROONCE1: may be left out (= "", as before); 32 lowercase hex when given
_TOPIC_CHARS = _ID_CHARS | {":"}
MAX_TOPIC_ID_CHARS = 64
DROPPED = {"transcripts": 0}  # bad transcript entries present() dropped; the cap trim is not counted
DROPPED.update(board=0, remaining=0, topics=0)  # pane values present() had to clean (FACEPORTGAP3)
DROPPED.update(topic_switch=0, recap=0)  # non-bool view flags present() turned into False (FACETOPICCMD1B)
DROPPED.update(jobs=0)  # a jobs value that is not JOBVIEW1 output, turned into None (FACEJOBS1)
DROPPED.update(speech_available=0)  # FACESPEAKBIND1A: a non-bool speech flag, turned into False
DROPPED.update(job_detail=0)  # AC3PORT1: a bad, unknown or repeated detail row, or a whole value that is no short list
_FLAGS = ("topic_switch", "recap", "speech_available")
_PANES = (
    ("board", pane_values.board, pane_values.is_canonical_board),
    ("remaining", pane_values.remaining, pane_values.is_canonical_remaining),
    ("topics", pane_values.topics, pane_values.is_canonical_topics),
)
# same invisible set as the talk card module;category C* covers bidi, zero-width and control chars
_INVISIBLE = frozenset(
    [0x034F, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x17B4, 0x17B5]
    + list(range(0x180B, 0x1810))
    + list(range(0xFE00, 0xFE10))
    + list(range(0xE0100, 0xE01F0))
)


class _Record:
    """Frozen value record: fields are __slots__, later fields may have _defaults."""

    __slots__ = ()
    _defaults: dict = {}

    def __init__(self, *args, **kwargs):
        values = {**self._defaults, **dict(zip(self.__slots__, args)), **kwargs}
        if len(args) > len(self.__slots__) or set(values) != set(self.__slots__):
            raise TypeError(f"{type(self).__name__} takes fields {self.__slots__}")
        for name in self.__slots__:
            object.__setattr__(self, name, values[name])

    def __setattr__(self, name, value):
        raise AttributeError(f"{type(self).__name__} is frozen")

    def __delattr__(self, name):
        raise AttributeError(f"{type(self).__name__} is frozen")

    def _key(self):
        return tuple(getattr(self, name) for name in self.__slots__)

    def __eq__(self, other):
        return type(other) is type(self) and other._key() == self._key()

    def __hash__(self):
        return hash(self._key())

    def __repr__(self):
        return f"{type(self).__name__}{self._key()!r}"


class Refusal(_Record):
    __slots__ = ("reason",)


class Chip(_Record):
    __slots__ = ("name", "size", "kind", "attachment_id", "origin", "phone", "state")
    _defaults = {"attachment_id": "", "origin": "", "phone": "", "state": ""}


class Row(_Record):
    __slots__ = ("entry_id", "kind", "who", "label", "text", "time", "chips", "card_id", "buttons",
                 "as_picture",  # ASIMAGE2: Salih asked in words for this reply as a picture
                 "failed")
    _defaults = {"chips": (), "card_id": None, "buttons": (), "as_picture": False, "failed": False}


class Transcript(_Record):
    __slots__ = ("blob_id", "state", "text", "truncated", "reason")
    _defaults = {"text": "", "truncated": False, "reason": ""}


class ViewModel(_Record):
    __slots__ = (
        "rows", "ring", "focus_label", "mode", "window", "open_cards", "link", "transcripts",
        "board", "remaining", "topics", "topic_switch", "recap", "draft_chips", "phone_ready", "speech", "jobs",
        "speech_available",
        "conveyor_requests",
        "folded",
        "newer",
        "proposals",
        "waiting",
        "remaining_ids",
        "dictation_available",
        "job_detail",
        "warm",
        "alert",
        "sent_ids",
        "holo",
        "can_start",
    )
    _defaults = {
        "open_cards": frozenset(), "link": "unknown", "transcripts": (),
        "board": {}, "remaining": None, "topics": {"group": "", "topics": []},
        "topic_switch": False, "recap": False, "draft_chips": (), "phone_ready": False,
        "speech": None,  # VIEWDEV1: an empty private place; SPEAKPORT1 fills it
        "jobs": None,  # FACEJOBS1: JOBVIEW1 output as is; None = no job source, nothing drawn
        "speech_available": False,  # FACESPEAKBIND1A: True only when the service built a Speaker; shared
        "conveyor_requests": (),  # FACECONVCTL1: private, this device's last twenty conveyor requests
        "folded": 0,  # FACECILA4C: rows above this device's paged window; 0 = newest (only a device view sets it)
        "newer": 0,  # FACECILA4D K72: rows below this device's paged window; > 0 = paged, 0 = newest
        "proposals": (),  # REMAININGADD1: the newest deferred inbox records, () = none
        "waiting": 0,  # TURNQUEUE1R: typed turns queued behind the one being asked, 0..WAITING_MAX; shared
        "remaining_ids": (),  # REMAININGADD1Q: item ids parallel to remaining["rows"], () = none (old service)
        "dictation_available": True,  # DICTAVAIL1: False only when the service has no STT engine; shared
        "job_detail": (),  # AC3PORT1: progress rows for ids in jobs, () = none; shared
        "warm": None,  # E1SHOW1: {"on", "minutes"} of the warm brain, None = no source, no chip; shared
        "alert": None,  # E3PORT1: {"id", "tier", "text", "step"} of the one alert to show, None = no alert; shared
        # NITROONCE1FIX: the send ids this device's send_text was last accepted with, at most SENT_IDS; only a device
        # view sets it. None = this service tells none (an older one), so a window clears no draft by itself.
        "sent_ids": None,
        "holo": None,  # E2WIRE1: {"kind", "title", "text"} of the one open card, None = none; the asking window only
        "can_start": False,  # OWNWIN1: True only in the view of this PC's own window, when the service can start a job
    }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for name, normalize, _ in _PANES:  # a default is a fresh plain value, never the shared one
            if getattr(self, name) is self._defaults[name]:
                object.__setattr__(self, name, normalize(None))

    def __hash__(self):  # pane values are plain dicts: hash the frozen fields only (equal views stay equal)
        return hash(self._key()[:8])


class Command(_Record):
    __slots__ = ("name", "text", "path", "mode", "card_id", "choice", "size", "entry_id", "blob_id", "topic_id",
                 "attachment_id", "job_id", "action", "slice", "n", "proposal_id", "item_id",
                 "index", "job",
                 "family", "effort", "alert_id", "send_id")
    _defaults = {**dict.fromkeys(("text", "path", "mode", "card_id", "choice", "size", "entry_id", "blob_id")),
                 "topic_id": "", "attachment_id": "", "job_id": "", "action": "", "slice": "", "n": None, "proposal_id": "", "item_id": "",
                 "index": None, "job": "",
                 "family": "", "effort": "", "alert_id": "", "send_id": ""}


def clean(value, limit=MAX_TEXT_CHARS, newlines=True):
    """Display copy of value: no control/format/bidi/invisible char, at most limit chars."""
    if type(value) is not str:
        return ""
    out = []
    for ch in value[: limit * 4]:
        if (newlines and ch in "\n\t") or (ch.isprintable() and ord(ch) not in _INVISIBLE):
            out.append(ch)
        elif ch.isspace():
            out.append(" ")  # odd separators (NBSP, line separator) still split words
    return "".join(out)[:limit]


def _time(ts):
    """HH:MM as written in an ISO timestamp (no zone conversion), else ""."""
    if type(ts) is not str or not 16 <= len(ts) <= 64 or ts[10] not in "T " or ts[13] != ":":
        return ""
    hh, mm = ts[11:13], ts[14:16]
    ok = (hh + mm).isascii() and (hh + mm).isdigit() and int(hh) < 24 and int(mm) < 60
    return f"{hh}:{mm}" if ok else ""


def _known(value, choices):
    """Exact str in choices: a str subclass with its own __eq__ never matches."""
    return type(value) is str and value in choices


def _plain(mapping):
    """Exact dict with exact-str keys: a key subclass could alias a field by hash and __eq__."""
    return type(mapping) is dict and all(type(k) is str for k in mapping)


def _chip(attachment):
    if not _plain(attachment):
        return Chip("dosya", None, "file")
    raw = attachment.get("name")
    raw = raw if type(raw) is str else attachment.get("path")
    name = clean(raw, MAX_LABEL_CHARS * 4, newlines=False)
    name = name.replace("\\", "/").replace(":", "/").rsplit("/", 1)[-1].strip(" .")
    name = name[-MAX_LABEL_CHARS:] or "dosya"
    size = attachment.get("size")
    size = size if type(size) is int and 0 <= size <= MAX_SIZE else None
    kind = attachment.get("kind")
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    kind = kind if _known(kind, CHIP_KINDS) else ext if ext in CHIP_KINDS else "file"
    return Chip(name, size, kind)


def _card_id(value):
    ok = (
        type(value) is str and value.startswith("card-") and len(value) <= MAX_LABEL_CHARS
        and value.isascii() and value.isprintable() and " " not in value
    )
    return value if ok else None


def _row(entry):
    entry_id = entry.get("id")
    entry_id = entry_id if type(entry_id) is int or type(entry_id) is str else None
    kind, who = entry.get("kind"), entry.get("who")
    time = _time(entry.get("ts"))
    if not (_known(kind, KINDS) and _known(who, WHO)):
        kind = who = None
    card_id = _card_id(entry.get("card_id")) if kind == "approval_card" else None
    if kind is None or (kind == "approval_card" and card_id is None):
        return Row(entry_id, "unsupported", WHO["system"], "", UNSUPPORTED, time)
    label = "Telefon" if who == "salih" and _known(entry.get("source"), ("telegram",)) else ""
    if kind == "transcript":
        label = "Anladığım:"
    attachments = entry.get("attachments")
    chips = tuple(_chip(a) for a in attachments) if type(attachments) is list or type(attachments) is tuple else ()
    is_open = card_id is not None and _known(entry.get("state", "PENDING"), ("PENDING",))
    return Row(
        entry_id, kind, WHO[who], label, clean(entry.get("text")), time, chips,
        card_id, BUTTONS if is_open else (), entry.get("as_picture") is True,
        entry.get("failed") is True,  # only the real True singleton
    )


def _safe_row(entry):
    try:
        if _plain(entry):
            return _row(entry)
    except Exception:  # nosec B110 - a hostile entry becomes a neutral row, never dropped
        pass
    return Row(None, "unsupported", WHO["system"], "", UNSUPPORTED, "")


def _blob_id(value):
    """Exactly 32 lowercase hex chars; checked per char because this module imports nothing."""
    return type(value) is str and len(value) == 32 and all(ch in _HEX for ch in value)


SENT_IDS = 8  # NITROONCE1FIX: the accepted send ids a device view carries, the newest last


def is_sent_ids(value) -> bool:
    """ViewModel.sent_ids: None, or a tuple of at most SENT_IDS different send ids."""
    return value is None or (type(value) is tuple and len(value) <= SENT_IDS and len(set(value)) == len(value)
                             and all(_blob_id(i) for i in value))


def _transcript(item):
    """Transcript from an exact dict or Transcript, checked as given (never repaired), else None."""
    if type(item) is Transcript:
        item = dict(zip(Transcript.__slots__, item._key()))
    if not _plain(item) or set(item) != set(Transcript.__slots__):
        return None
    blob_id, state, text, truncated, reason = (item[f] for f in Transcript.__slots__)
    if not (_blob_id(blob_id) and _known(state, TRANSCRIPT_STATES) and type(text) is str
            and type(truncated) is bool and type(reason) is str):
        return None
    if state == "done":
        ok = reason == "" and len(text) <= MAX_TRANSCRIPT_CHARS and clean(text, MAX_TRANSCRIPT_CHARS) == text
    elif state == "failed":
        ok = text == "" and truncated is False and 0 < len(reason) <= MAX_REASON_CHARS and set(reason) <= _ID_CHARS
    else:
        ok = text == "" and truncated is False and reason == ""
    return Transcript(blob_id, state, text, truncated, reason) if ok else None


def _transcripts(items):
    kept = []
    for item in items:
        try:
            one = _transcript(item)
        except Exception:  # a hostile entry is dropped like any bad one
            one = None
        if one is None:
            DROPPED["transcripts"] += 1
        else:
            kept.append(one)
    return tuple(kept[-MAX_TRANSCRIPTS:])  # a ninth drops the oldest


def _pane(name, value, normalize, canonical):
    """The pane value cleaned by pane_values, then wire-safe; a value cleaning changed is counted (rounding is not,
    a stripped surrogate is). None is absent."""
    normal = normalize(value)
    stripped = _has_surrogate(normal)
    if value is not None and (stripped or not canonical(value)):
        DROPPED[name] += 1
    if stripped:  # a required text the strip emptied drops its item; caps, dedupe and lengths ran before the strip
        normal = normalize(_wire_safe(normal))
    return _wire_safe(normal)


def present(entries, status, focus, mode, window, link="unknown", transcripts=(),
            board=None, remaining=None, topics=None, topic_switch=False, recap=False, jobs=None,
            speech_available=False, proposals=None, waiting=0, job_detail=(),
            warm=None, alert=None):
    """View model of the window's last N entries, or a Refusal. Never raises."""
    try:
        if not is_waiting(waiting):
            return Refusal("waiting")
        if not is_canonical_warm(warm):
            return Refusal("warm")
        if type(alert) is dict:
            alert = dict(alert)  # E3PORT1: copied before the check, so the checked value is the shown one
        if not is_canonical_alert(alert):
            return Refusal("alert")
        if not (type(entries) is list or type(entries) is tuple):  # identity: `in` uses a metaclass __eq__
            return Refusal("entries must be a list")
        if not _plain(status) or not _known(status.get("ring"), RING_STATES):
            return Refusal("unknown ring state")
        if focus is not None and type(focus) is not str:
            return Refusal("focus must be a string or none")
        if type(mode) is not str or mode not in MODES:
            return Refusal("unknown reply mode")
        if type(window) is not str or window not in WINDOW_ROWS:
            return Refusal("unknown window size")
        if not _known(link, LINK_STATES):
            return Refusal("link")
        if not (type(transcripts) is list or type(transcripts) is tuple):
            return Refusal("transcripts must be a list")
        count = WINDOW_ROWS[window]
        rows = tuple(_safe_row(e) for e in entries[-count:]) if count else ()
        open_cards = frozenset(r.card_id for r in rows if r.buttons)
        row_ids = ()
        if type(remaining) is dict and "ids" in remaining:  # REMAININGADD1Q: the feed rides the row ids inside the document
            row_ids = pane_values.remaining_ids(remaining["ids"])
            remaining = {key: value for key, value in remaining.items() if key != "ids"}
            doc = pane_values.remaining(remaining)
            row_ids = row_ids if doc is not None and len(doc["rows"]) == len(row_ids) else ()
        given = {"board": board, "remaining": remaining, "topics": topics}
        panes = [_pane(name, given[name], normalize, canonical) for name, normalize, canonical in _PANES]
        flags = {"topic_switch": topic_switch, "recap": recap, "speech_available": speech_available}
        for name in _FLAGS:
            if type(flags[name]) is not bool:  # identity: an int 1 or a bool subclass is not True
                DROPPED[name] += 1
                flags[name] = False
        if is_canonical_jobs(jobs) and _has_surrogate(jobs):  # FACEJOBSPOL1: one lone surrogate never fails encode_view
            jobs = _wire_safe(jobs)  # canonical jobs hold no float, so this only strips surrogates into a new value
        if not is_canonical_jobs(jobs):  # a strip that empties a kind leaves no JOBVIEW1 value either
            DROPPED["jobs"] += 1
            jobs = None
        return ViewModel(
            rows, status["ring"], clean(focus, MAX_LABEL_CHARS, newlines=False), mode, window,
            open_cards, link, _transcripts(transcripts), *panes, **flags, jobs=jobs, proposals=tuple(pane_values.proposals(proposals)), remaining_ids=row_ids,
            waiting=waiting, job_detail=_job_detail(job_detail, jobs),
            warm=None if warm is None else dict(warm),
            alert=alert,
        )
    except Exception:
        return Refusal("view model could not be built")


WAITING_MAX = 3  # TURNQUEUE1R: the local service's QUEUE_DEPTH
LANES_MAX = 12  # LANECAP2: scripts/conveyor.py MAX_LANES_CAP; the window's one lane cap


def is_waiting(value):
    """True for a plain int 0..WAITING_MAX (bool is not int)."""
    return type(value) is int and 0 <= value <= WAITING_MAX


WARM_MINUTES_MAX = 30  # E1SHOW1: a warm process is closed after thirty minutes at the latest


def is_canonical_warm(value) -> bool:
    """E1SHOW1: None (no source) or exactly {"on": bool, "minutes": int 0..WARM_MINUTES_MAX}; cold has 0 minutes.

    The keys are closed, so no session or chat id can ride along. Never raises."""
    if value is None:
        return True
    if not _plain(value) or set(value) != {"on", "minutes"}:
        return False
    on, minutes = value["on"], value["minutes"]
    if type(on) is not bool or type(minutes) is not int:
        return False
    return 0 <= minutes <= (WARM_MINUTES_MAX if on else 0)


ALERT_TIERS = ("A", "B", "C")  # E3PORT1: attn_plan.TIERS and CHANNELS (no import of them here; a test keeps them equal)
ALERT_STEPS = ("ring", "toast", "telegram", "summary")
MAX_ALERT_CHARS = 200  # the text is one fixed sentence of attn_tiers


def is_canonical_alert(value) -> bool:
    """E3PORT1: None (no alert) or exactly {"id", "tier", "text", "step"}; nothing is repaired. Never raises."""
    if value is None:
        return True
    if not _plain(value) or set(value) != {"id", "tier", "text", "step"}:
        return False
    alert_id, text = value["id"], value["text"]
    if type(alert_id) is not str or not 0 < len(alert_id) <= MAX_LABEL_CHARS or not set(alert_id) <= _TOPIC_CHARS:
        return False
    if not _known(value["tier"], ALERT_TIERS) or not _known(value["step"], ALERT_STEPS):
        return False
    if type(text) is not str or len(text) > MAX_ALERT_CHARS or not text.strip():
        return False
    return clean(text, len(text), newlines=False) == text


HOLO_KINDS = ("text", "table")  # E2WIRE1: a picture has no checked way to the screen yet, so it is not a card kind
MAX_HOLO_CHARS = 64 * 1024


def is_canonical_holo(value) -> bool:
    """E2WIRE1: None (no card) or exactly {"kind", "title", "text"}; nothing is repaired. Never raises."""
    if value is None:
        return True
    if not _plain(value) or set(value) != {"kind", "title", "text"}:
        return False
    title, text = value["title"], value["text"]
    if not _known(value["kind"], HOLO_KINDS):
        return False
    if type(title) is not str or len(title) > MAX_LABEL_CHARS or clean(title, MAX_LABEL_CHARS, newlines=False) != title:
        return False
    if type(text) is not str or len(text) > MAX_HOLO_CHARS or not text.strip():
        return False
    return clean(text, MAX_HOLO_CHARS) == text


def _phone_entry(entry_id, view):
    if type(entry_id) is int:
        valid = 0 <= entry_id <= MAX_SIZE
    else:
        valid = (
            type(entry_id) is str and 0 < len(entry_id) <= MAX_LABEL_CHARS
            and not entry_id.startswith("card-") and clean(entry_id, MAX_LABEL_CHARS, newlines=False) == entry_id
        )
    return valid and type(view) is ViewModel and type(view.rows) is tuple and any(
        type(row) is Row and type(row.entry_id) is type(entry_id) and row.entry_id == entry_id
        and _known(row.who, (WHO["jarvis"],)) and _known(row.kind, KINDS)
        and row.kind != "approval_card" and row.card_id is None
        for row in view.rows
    )


def _output_chip(entry_id, index, view):
    """CHATFILEGATE1: index names a file chip of one reply row in this view; its name is never read."""
    if type(entry_id) is not str or not entry_id.startswith("reply:") or not _phone_entry(entry_id, view):
        return False
    rows = [row for row in view.rows if row.entry_id == entry_id]
    if len(rows) != 1 or type(rows[0].chips) is not tuple:  # two rows of one id: which file is a guess
        return False
    if type(index) is not int or not 0 <= index < len(rows[0].chips):
        return False
    chip = rows[0].chips[index]
    return (type(chip) is Chip and _known(chip.kind, ("file",)) and _known(chip.origin, ("",))
            and _known(chip.attachment_id, ("",)))


def is_attachment_id(value) -> bool:
    """att_ then 16 lowercase hex chars (no re here: the FACESHELL1 import cap)."""
    return type(value) is str and len(value) == 20 and value[:4] == "att_" and all(ch in _HEX for ch in value[4:])


def is_workbook(name) -> bool:
    """XLSXLABEL1: only an .xlsx file has a read-back state to show."""
    return type(name) is str and name.lower().endswith(".xlsx")


def given_fields(name, given) -> tuple:
    """NITROONCE1: the fields of one command: its fixed ones and the optional ones that are in `given`."""
    return (*COMMANDS[name], *(f for f in OPTIONAL.get(name, ()) if f in given))


def command_fields(command) -> dict:
    """The fields a Command carries, an optional one only when it is set (so old bytes stay as they were)."""
    given = [f for f in OPTIONAL.get(command.name, ()) if getattr(command, f) != Command._defaults[f]]
    return {f: getattr(command, f) for f in given_fields(command.name, given)}


def _command(command, view, origin):
    if not _plain(command):  # a subclass or an aliasing key could hide or forge fields
        return Refusal("command must be a mapping")
    name = command.get("name")
    if type(name) is not str or name not in COMMANDS:
        return Refusal("unknown command")
    if name in ("pair_code", "remaining_start", "work_go", "phone_approve_on", "phone_approve_off",
                "view_open", "view_close") and origin == "remote":
        return Refusal("local_only")
    if view is not None and name not in ("resize", "pair_code"):
        if type(view) is not ViewModel or not _known(view.link, ("ok",)):
            return Refusal("link")
    fields = given_fields(name, command)
    if set(command) != {"name", *fields}:
        return Refusal("unexpected or missing command fields")
    args = {f: command[f] for f in fields}
    if any(type(value) is not str for field, value in args.items() if field not in ("entry_id", "n", "index")):
        return Refusal("command fields must be strings")
    if (name == "conveyor_control" or args.get("n") is not None or args.get("action")) and not (  # FACECONVCTL1: n is an int 0..LANES_MAX, never a bool
            args.get("action") in CONTROL_ACTIONS and len(args.get("slice", "")) <= 64
            and set(args.get("slice", "")) <= _SLICE_CHARS and type(args.get("n")) is int and 0 <= args["n"] <= LANES_MAX):
        return Refusal("conveyor control fields out of range")
    if name == "send_text" and not (args["text"].strip() and len(args["text"]) <= MAX_SEND_CHARS):
        return Refusal("text must be non-empty and within the cap")
    if "send_id" in args and not _blob_id(args["send_id"]):
        return Refusal("send id must be 32 lowercase hex chars")
    if name == "attach_file" and not (args["path"] and len(args["path"]) <= MAX_PATH_CHARS):
        return Refusal("path must be non-empty and within the cap")
    if name == "set_mode" and args["mode"] not in MODES:
        return Refusal("unknown reply mode")
    if name == "resize" and args["size"] not in WINDOW_ROWS:
        return Refusal("unknown window size")
    if name == "send_to_phone" and not _phone_entry(args["entry_id"], view):
        return Refusal("entry is not a sendable JARVIS row in the view")
    if name in ("transcript_clear", "attach_blob") and not _blob_id(args["blob_id"]):
        return Refusal("blob id must be 32 lowercase hex chars")
    if name == "topic_open" and not (
        0 < len(args["topic_id"]) <= MAX_TOPIC_ID_CHARS and set(args["topic_id"]) <= _TOPIC_CHARS
    ):
        return Refusal("topic id must be 1-64 of A-Za-z0-9._:-")
    if name in ("stop_job", "work_go") and not _job_id_ok(args["job_id"]):
        return Refusal("job id must follow the job id rule")
    if name == "speak_request" and not _phone_entry(args["entry_id"], view):  # K41-a: the send_to_phone rule
        return Refusal("unknown_entry")
    if name == "output_get" and not _blob_id(args["job"]):
        return Refusal("bad_job")
    if name in ("output_get", "view_open") and not _output_chip(args["entry_id"], args["index"], view):
        return Refusal("unknown_output")
    if name in ("detach", "attachment_to_phone") and not is_attachment_id(args["attachment_id"]):
        return Refusal("attachment id must be att_ and 16 lowercase hex chars")
    if name == "remaining_add" and not 0 < len(args["proposal_id"]) <= 64:  # REMAININGADD1: an inbox file stem
        return Refusal("unknown_proposal")
    if name in ("remaining_remove", "remaining_start") and not (len(args["item_id"]) == 16 and set(args["item_id"]) <= set("0123456789abcdef")):
        return Refusal("unknown_item")
    if name == "card_tap":
        if args["choice"] not in CHOICES:
            return Refusal("unknown card choice")
        cards = view.open_cards if type(view) is ViewModel else None
        plain = type(cards) is frozenset and all(type(c) is str for c in cards)
        if not plain or args["card_id"] not in cards:
            return Refusal("card is not open in the view")
    if name == "alert_seen":  # E3PORT1: only the alert this view shows can be marked as seen
        alert = view.alert if type(view) is ViewModel else None
        if alert is None or not is_canonical_alert(alert) or args["alert_id"] != alert["id"]:
            return Refusal("unknown_alert")
    return Command(name, **args)


LOCAL_DEVICE = "local"  # VIEWDEV1: the in-process window's fixed device id
PRIVATE_FIELDS = ("draft_chips", "speech", "conveyor_requests", "holo")  # VIEWDEV1: the one list of per-device view fields


def is_device(value) -> bool:
    """A NETDEVICE1 id (16 lowercase hex chars) or LOCAL_DEVICE; type first, so no __eq__ runs."""
    if type(value) is not str:
        return False
    return value == LOCAL_DEVICE or (len(value) == 16 and all(ch in _HEX for ch in value))


def common_view(view):
    """The view with every private field at its default: what any device may see."""
    if all(getattr(view, f) == ViewModel._defaults[f] for f in PRIVATE_FIELDS):
        return view  # nothing private: the same object, so an unchanged view stays identical
    fields = {name: getattr(view, name) for name in ViewModel.__slots__}
    return ViewModel(**{**fields, **{f: ViewModel._defaults[f] for f in PRIVATE_FIELDS}})


def device_view(view, layer):
    """The common view plus one device's private layer (only PRIVATE_FIELDS are taken)."""
    fields = {name: getattr(view, name) for name in ViewModel.__slots__}
    return ViewModel(**{**fields, **{f: ViewModel._defaults[f] for f in PRIVATE_FIELDS},
                        **{f: layer[f] for f in PRIVATE_FIELDS if f in layer}})


def _chip_ids(view):
    chips = (*view.draft_chips, *(c for r in view.rows for c in r.chips))
    return {c.attachment_id for c in chips if type(c) is Chip}


def validate(command, view=None, origin="local", device=None):
    """Typed Command for one window command, or a Refusal. Never raises.

    With a device, the view is that device's view: a chip command must name a chip in it.
    """
    try:
        if not _known(origin, ORIGINS):
            return Refusal("origin")
        if device is not None and not is_device(device):
            return Refusal("bad_device")
        result = _command(command, view, origin)
        if device is not None and type(result) is Command and result.name in ("detach", "attachment_to_phone"):
            if type(view) is not ViewModel or result.attachment_id not in _chip_ids(view):
                return Refusal("chip is not in this device's view")
        return result
    except Exception:
        return Refusal("command could not be validated")


class FakeService:
    """UI-test stand-in: records commands, replays scripted view models in order."""

    def __init__(self, views=(), transcripts=(), board=None, remaining=None, topics=None,
                 topic_switch=False, recap=False):
        self.views = list(views)
        self.transcripts = list(transcripts)
        self.board = {} if board is None else board  # FACEPORTGAP3: the three pane feeds, held as given
        self.remaining = remaining
        self.topics = {"group": "", "topics": []} if topics is None else topics
        self.topic_switch = topic_switch  # FACETOPICCMD1B: the two view flags, held as given
        self.recap = recap
        self.current = None
        self.commands = []
        self.refused = []

    def view(self, device=None):  # VIEWDEV1: one shared view; the device is accepted and ignored
        """Next scripted view model; the last one repeats; None when nothing is scripted."""
        if self.views:
            self.current = self.views.pop(0) if len(self.views) > 1 else self.views[0]
        return self.current

    def send(self, command):
        """Validate against the last replayed view; record the Command or the Refusal."""
        result = validate(command, self.current)
        (self.refused if isinstance(result, Refusal) else self.commands).append(result)
        return result


# FACECONVCTL1: the conveyor controls the Konveyor tab offers; stop_slice is never offered (K41).
CONTROL_ACTIONS = ("pause", "resume", "set_lanes", "hold_slice", "release_slice", "prio_up", "prio_down")
_SLICE_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")
_REQUEST_KEYS = frozenset({"id", "action", "slice", "created"})


def is_canonical_conveyor_requests(value):
    """FACECONVCTL1: this device's last twenty conveyor requests, each exactly
    {id, action, slice, created}; never raises."""
    try:
        if type(value) is not tuple or len(value) > 20:
            return False
        for item in value:
            if type(item) is not dict or set(item) != _REQUEST_KEYS:
                return False
            rid, action, sid, created = item["id"], item["action"], item["slice"], item["created"]
            if not _blob_id(rid):  # conv_request ids are 32 lowercase hex
                return False
            if type(action) is not str or action not in CONTROL_ACTIONS:
                return False
            if type(sid) is not str or len(sid) > 64 or not set(sid) <= _SLICE_CHARS:
                return False
            if type(created) is not int or not 0 <= created <= 4_102_444_800:
                return False
        return True
    except Exception:
        return False


def is_canonical_proposals(value) -> bool:
    """REMAININGADD1: a ViewModel.proposals tuple in canonical form."""
    return type(value) is tuple and pane_values.is_canonical_proposals(list(value))


def is_canonical_remaining_ids(value) -> bool:
    """REMAININGADD1Q: a ViewModel.remaining_ids tuple in canonical form, () or one to twenty item ids."""
    return type(value) is tuple and (value == () or pane_values.remaining_ids(value) == value)
