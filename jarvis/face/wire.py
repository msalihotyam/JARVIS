"""FACEWIRE1C: wire form between the face service (server) and a window (client).

Pure: port records <-> bytes; no socket, no HTTP code. Only WireError leaves a public
function. The window never assumes a local service, so every decode checks every value
against the port's own constants and clean(); the encoders run the same checks.

GET /view?since=<n>&boot=<id> waiting rule (server note only): boot missing or different
-> answer at once; same boot -> answer when version > since, else 204 after 25 s.
A view carries "transcripts" (port.Transcript dicts) only when it has any; a bad entry is a
WireError("transcripts"), the wire never repairs one. A blob POST carries
raw bytes, X-Face-Kind audio|file, X-Face-Name percent-encoded UTF-8, no query string.
SPEAKBLOB0 (additive, WIRE stays 1): GET /blob/out/<kind>/<id>/<i> with the device key,
kind "speech" (200 audio/wav body) or "output" (CHATFILEGATE1: 200 application/octet-stream
body), id 32 lowercase hex, i 0..255 without leading zero;
404 for missing / other device / expired, 409 {"reason":"not_ready"}, 429 busy, 405 not GET,
414 path over 128 bytes, 400 query / body / % / "..".
"""
import json
import re

import jarvis.face.port as port

WIRE = 1
WIRE_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}", re.ASCII)  # same as the talk boundary id
MAX_COMMAND_BYTES = 64 * 1024
MAX_VIEW_BYTES = 2 * 1024 * 1024
MAX_DEPTH = 16
MAX_INT = 2**53
MAX_NAME_CHARS = 120
MAX_LOCK_MINUTES = 24 * 60
BLOB_KINDS = ("audio", "file")
VIEW_WAIT_SECONDS = 25
STATUS_OK = 200
STATUS_REFUSED = 200
STATUS_NO_CHANGE = 204
STATUS_MALFORMED = 400
STATUS_UNAUTHORIZED = 401  # also every pairing error
STATUS_NOT_FOUND = 404
STATUS_SERVER_ERROR = 500
EMPTY_BODY = frozenset({204, 400, 401, 404, 500})
OUTBOX_PREFIX = "/blob/out/"  # SPEAKBLOB0 per-device outbox download
OUTBOX_KINDS = ("speech", "output")
MAX_OUTBOX_PATH = 128
STATUS_METHOD = 405
STATUS_NOT_READY = 409
STATUS_TOO_LONG = 414
STATUS_BUSY = 429
OUTBOX_NOT_READY = b'{"reason":"not_ready"}'
_OUTBOX_RE = re.compile(r"/blob/out/(speech|output)/([0-9a-f]{32})/(0|[1-9][0-9]{0,2})", re.ASCII)


def parse_outbox_path(path):
    """(kind, job_id, index) for a well-formed outbox path, else None; never raises."""
    try:
        found = _OUTBOX_RE.fullmatch(path) if type(path) is str else None
        if found is None or int(found.group(3)) > 255:
            return None
        return found.group(1), found.group(2), int(found.group(3))
    except Exception:
        return None

_CODE_RE = re.compile(r"[0-9]{8}", re.ASCII)
_TIME_RE = re.compile(r"(?:(?:[01][0-9]|2[0-3]):[0-5][0-9])?", re.ASCII)
_NAME_RE = re.compile(r"(?:[!-$&-~]|%[0-9A-Fa-f]{2})+", re.ASCII)  # printable ASCII, no space, % only as %HH
_HEX_RE = re.compile(rb"%([0-9A-Fa-f]{2})")
_QUERY_RE = re.compile(r"(since|boot)=([A-Za-z0-9_.-]{1,128})", re.ASCII)
_SINCE_RE = re.compile(r"[0-9]{1,16}", re.ASCII)
_SURROGATE_RE = re.compile("[\ud800-\udfff]")
_SAFE = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")
_ROW_KINDS = (*port.KINDS, "unsupported")
_CHIP_KINDS = (*port.CHIP_KINDS, "file")
_WHO = tuple(port.WHO.values())


class WireError(Exception):
    """Typed wire failure; reason is a token in the port id charset."""

    def __init__(self, reason):
        self.reason = reason if type(reason) is str and WIRE_ID_RE.fullmatch(reason) else "wire"
        super().__init__(self.reason)


def _public(fn):
    """Only WireError leaves: any other failure becomes WireError(encode|decode|parse)."""
    token = fn.__name__.split("_", 1)[0]

    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except WireError:
            raise
        except Exception:
            raise WireError(token) from None

    wrapper.__name__, wrapper.__qualname__, wrapper.__doc__ = fn.__name__, fn.__qualname__, fn.__doc__
    return wrapper


def _check(ok, reason):
    if not ok:
        raise WireError(reason)


def _pairs(pairs):
    out = {}
    for key, value in pairs:
        _check(key not in out, "duplicate_key")
        out[key] = value
    return out


def _int(text):
    _check(len(text.lstrip("-")) <= 16 and -MAX_INT <= int(text) <= MAX_INT, "int_range")
    return int(text)


def _constant(text):
    raise WireError("number")


def _load(body, limit):
    _check(type(body) is bytes, "body")
    _check(len(body) <= limit, "too_large")  # before any parsing
    _check(not body.startswith(b"\xef\xbb\xbf"), "utf8")
    try:
        text = body.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise WireError("utf8") from None
    try:
        return json.loads(text, object_pairs_hook=_pairs, parse_int=_int, parse_constant=_constant)
    except (ValueError, RecursionError):
        raise WireError("json") from None


def _walk(value, depth=1):
    if type(value) is float:
        raise WireError("number")
    if type(value) is str:
        _check(not _SURROGATE_RE.search(value), "utf8")
    elif type(value) is dict or type(value) is list:
        _check(depth <= MAX_DEPTH, "depth")
        for item in (*value, *value.values()) if type(value) is dict else value:
            _walk(item, depth + 1)


def _message(body, limit, *shapes):
    """Parsed object whose keys besides "wire" are exactly one of shapes."""
    data = _load(body, limit)
    _check(type(data) is dict, "shape")
    _check(type(data.get("wire")) is int and data["wire"] == WIRE, "wire_version")
    _walk(data)
    keys = set(data) - {"wire"}
    _check(any(keys == shape for shape in shapes), "shape")
    return data


def _dumps(data):
    text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return text.encode("utf-8")


def _one(value, choices):
    return type(value) is str and value in choices


def _shown(value, limit, newlines):
    return type(value) is str and port.clean(value, limit, newlines) == value


def _id(value):
    return type(value) is str and WIRE_ID_RE.fullmatch(value) is not None


def _fields(data, record):
    return type(data) is dict and set(data) == set(record.__slots__)


def _record(record):
    return {name: getattr(record, name) for name in type(record).__slots__}


def _refused(data):
    reason = data["refused"]
    _check(_shown(reason, port.MAX_LABEL_CHARS, False) and reason != "", "refused")
    return port.Refusal(reason)


def _refused_body(refusal):
    return _dumps({"wire": WIRE, "refused": _refused({"refused": refusal.reason}).reason})


def _chip(data):
    slots = set(port.Chip.__slots__)  # the FACEPORTGAP4B attachment fields are optional: absent means ""
    _check(type(data) is dict and slots - set(port.Chip._defaults) <= set(data) <= slots, "chip")
    name, size = data["name"], data["size"]
    attachment_id = data.get("attachment_id", "")
    ok = (
        _shown(name, port.MAX_LABEL_CHARS, False) and name != "" and not any(c in name for c in "/\\:")
        and (size is None or type(size) is int and 0 <= size <= port.MAX_SIZE)
        and _one(data["kind"], _CHIP_KINDS)
        and (attachment_id == "" or port.is_attachment_id(attachment_id))
        and _one(data.get("origin", ""), port.CHIP_ORIGINS) and _one(data.get("phone", ""), port.PHONE_STATES)
        and _one(data.get("state", ""), port.CHIP_STATES)
    )
    _check(ok, "chip")
    return port.Chip(**data)


def _row(data):
    slots = set(port.Row.__slots__)  # "failed" (FACEROWFAILED1) and "as_picture" are optional: absent means False
    _check(type(data) is dict and slots - {"failed", "as_picture"} <= set(data) <= slots, "row")
    entry_id, card, time = data["entry_id"], data["card_id"], data["time"]
    ok = (
        (entry_id is None or type(entry_id) is int or _shown(entry_id, port.MAX_LABEL_CHARS, False) and entry_id != "")
        and _one(data["kind"], _ROW_KINDS) and _one(data["who"], _WHO)
        and _shown(data["label"], port.MAX_LABEL_CHARS, False) and _shown(data["text"], port.MAX_TEXT_CHARS, True)
        and type(time) is str and _TIME_RE.fullmatch(time) is not None
        and (type(card) is str and port._card_id(card) == card if data["kind"] == "approval_card" else card is None)
        and type(data["chips"]) is list and type(data["buttons"]) is list
    )
    _check(ok, "row")
    buttons = tuple(tuple(b) if type(b) is list else b for b in data["buttons"])
    _check(buttons in ((), port.BUTTONS) and (card is not None or not buttons), "row")
    chips = tuple(_chip(c) for c in data["chips"])
    return port.Row(**{**data, "chips": chips, "buttons": buttons, "failed": data.get("failed") is True,
                       "as_picture": data.get("as_picture") is True and data["who"] == port.WHO["jarvis"]})


def _chip_data(chip):
    data = _record(chip)
    for name, value in port.Chip._defaults.items():
        if data[name] == value:
            del data[name]  # omitted at the default: chips without an attachment stay byte-identical
    return data


def _row_data(row):
    data = {**_record(row), "chips": [_chip_data(c) for c in row.chips], "buttons": [list(b) for b in row.buttons]}
    if not row.failed:
        del data["failed"]  # omitted at the default: rows of a reply that did not fail stay byte-identical
    if not row.as_picture:
        del data["as_picture"]  # ASIMAGE2: likewise
    return data


def _transcripts(items):
    """Exact Transcripts, rebuilt through port.present(); anything it would drop is refused."""
    _check(type(items) is list and 0 < len(items) <= port.MAX_TRANSCRIPTS, "transcripts")
    _check(all(_fields(t, port.Transcript) for t in items), "transcripts")
    exact = tuple(port.Transcript(**t) for t in items)
    built = port.present([], {"ring": "idle"}, None, port.MODES[0], "ring", "unknown", items)
    _check(type(built) is port.ViewModel and built.transcripts == exact, "transcripts")
    return exact


_PANES = (
    ("board", port.is_canonical_board),
    ("remaining", port.is_canonical_remaining),
    ("topics", port.is_canonical_topics),
    ("jobs", port.is_canonical_jobs),  # FACEJOBS1: None (no job source) is the default, never written
)
_FLAGS = ("topic_switch", "recap", "phone_ready", "speech_available", "dictation_available", "can_start")  # view flags
# (FACETOPICCMD1B, FACEPORTGAP4B, FACESPEAKBIND1A, DICTAVAIL1, OWNWIN1): written only when not the default, so dictation_available only while False;
# a non-bool flag refuses the whole view (0 == False would hide it)
_OPTIONAL = frozenset({"transcripts", "draft_chips", "speech", "conveyor_requests", "folded", "newer", "proposals", "waiting", "remaining_ids", "job_detail", "warm", "alert", "sent_ids", "holo", *(name for name, _ in _PANES), *_FLAGS})  # absent means the default


FOLDED_MAX = 2**31 - 1
_TURN_RE = re.compile(r"in:pc:[A-Za-z0-9_.-]{1,128}", re.ASCII)  # FACECILA4D K74: the turn id a send_text made


def _folded(value):
    """FACECILA4C: rows above (folded) or below (newer, K72) a paged window, a plain int 0..FOLDED_MAX (F5: a Qt int; a bool is not one here)."""
    return type(value) is int and 0 <= value <= FOLDED_MAX


def _turn(value):
    """FACECILA4D K74: a send_text result names the turn it made, {"turn": "in:pc:<boot>-<n>"}, nothing else."""
    return (type(value) is dict and set(value) == {"turn"} and type(value["turn"]) is str
            and _TURN_RE.fullmatch(value["turn"]) is not None)


def _panes(data):
    """Exact pane values, rebuilt through port.present(); a non-canonical one is refused."""
    given = {}
    for name, canonical in _PANES:
        if name in data:
            _check(canonical(data[name]), "view")
            given[name] = data[name]
    if not given:
        return {}
    built = port.present([], {"ring": "idle"}, None, port.MODES[0], "ring", **given)
    _check(type(built) is port.ViewModel and all(getattr(built, n) == v for n, v in given.items()), "view")
    return {name: getattr(built, name) for name in given}


def _view(data):
    slots = set(port.ViewModel.__slots__)
    _check(type(data) is dict and slots - _OPTIONAL <= set(data) <= slots, "view")
    _check(all(type(data[name]) is bool for name in _FLAGS if name in data), "view")
    _check("speech" not in data or (data["speech"] is not None and port.is_canonical_speech(data["speech"])), "view")  # SPEAKPORT1: absent means none; an explicit null is not canonical
    _check(data.get("jobs", 0) is not None, "view")  # FACEJOBS1: absent means no source; an explicit null is not canonical
    _check("conveyor_requests" not in data or (type(data["conveyor_requests"]) is list and data["conveyor_requests"] != [] and port.is_canonical_conveyor_requests(tuple(data["conveyor_requests"]))), "view")  # FACECONVCTL1: present means non-empty
    _check(_folded(data.get("folded", 0)), "view")  # FACECILA4C: absent means newest
    _check(_folded(data.get("newer", 0)), "view")  # FACECILA4D K72: absent means newest (not paged)
    _check("proposals" not in data or (type(data["proposals"]) is list and data["proposals"] != []
                                       and port.is_canonical_proposals(tuple(data["proposals"]))), "view")  # REMAININGADD1
    _check(port.is_waiting(data.get("waiting", 0)), "view")  # TURNQUEUE1R: absent (an old server) means 0
    _check("remaining_ids" not in data or (type(data["remaining_ids"]) is list and data["remaining_ids"] != []
                                           and port.is_canonical_remaining_ids(tuple(data["remaining_ids"]))), "view")  # REMAININGADD1Q
    _check("warm" not in data or (data["warm"] is not None and port.is_canonical_warm(data["warm"])), "view")  # E1SHOW1: absent means no source
    _check("alert" not in data or (data["alert"] is not None and port.is_canonical_alert(data["alert"])), "view")  # E3PORT1: absent means no alert
    sent = data.get("sent_ids", [])  # NITROONCE1FIX: absent means the service tells none; an empty list is "none yet"
    _check(type(sent) is list and all(type(i) is str for i in sent) and port.is_sent_ids(tuple(sent)), "view")
    _check("holo" not in data or (data["holo"] is not None and port.is_canonical_holo(data["holo"])), "view")  # E2WIRE1: absent means no card
    panes = _panes(data)
    _check("job_detail" not in data or (type(data["job_detail"]) is list and data["job_detail"] != []
                                        and port.is_canonical_job_detail(tuple(data["job_detail"]), panes.get("jobs"))), "view")  # AC3PORT1
    transcripts = _transcripts(data["transcripts"]) if "transcripts" in data else ()
    drafts = data.get("draft_chips", [None])  # present means non-empty: an empty list is never written
    _check(type(drafts) is list and drafts != [], "view")
    drafts = tuple(_chip(c) for c in drafts) if "draft_chips" in data else ()
    rows, cards, window = data["rows"], data["open_cards"], data["window"]
    ok = (
        type(rows) is list and _one(data["ring"], port.RING_STATES) and _one(data["mode"], port.MODES)
        and _one(window, tuple(port.WINDOW_ROWS)) and _one(data["link"], port.LINK_STATES)
        and _shown(data["focus_label"], port.MAX_LABEL_CHARS, False)
        and len(rows) <= port.WINDOW_ROWS[window]
        and type(cards) is list and all(type(c) is str for c in cards) and cards == sorted(set(cards))
    )
    _check(ok, "view")
    rows = tuple(_row(r) for r in rows)
    _check(set(cards) == {r.card_id for r in rows if r.buttons}, "open_cards")
    return port.ViewModel(**{**data, "rows": rows, "open_cards": frozenset(cards), "transcripts": transcripts,
                             "draft_chips": drafts, "conveyor_requests": tuple(data.get("conveyor_requests", ())),
                                  "proposals": tuple(data.get("proposals", ())),
                             "remaining_ids": tuple(data.get("remaining_ids", ())),
                             "job_detail": tuple(data.get("job_detail", ())),
                             "sent_ids": tuple(sent) if "sent_ids" in data else None, **panes})


@_public
def decode_view(body):
    """(boot, version, ViewModel) from a view envelope, or WireError."""
    data = _message(body, MAX_VIEW_BYTES, {"boot", "version", "view"})
    _check(_id(data["boot"]), "boot")
    _check(type(data["version"]) is int and data["version"] >= 0, "version")
    return data["boot"], data["version"], _view(data["view"])


VIEW_WAITS_HEADER = "X-Face-Waits"  # TURNLANE1FIX F7: a window that reads "waiting" sends it as "1"
VIEW_SENDS_HEADER = "X-Face-Sends"  # NITROONCE1FIX: a window that reads "sent_ids" sends it as "1"
VIEW_STARTS_HEADER = "X-Face-Starts"  # OWNWIN1: a window that reads "can_start" sends it as "1"
VIEW_PICTURES_HEADER = "X-Face-Pictures"  # ASIMAGE2: a window that reads a row's "as_picture" sends it as "1"
VIEW_BRAIN_HEADER = "X-Face-Brain"  # BRAINPICK4: GET /view with it as "1" answers the brain pick, not the view
MAX_BRAIN_BYTES = 4096
_BRAIN_WORD = re.compile(r"[a-z]{1,16}")


@_public
def decode_brain(body):
    """BRAINPICK4: {family, effort, menu} as brain_pick() gives it, or WireError. Every string is one short
    lower-case word, so no path and no file text fits in; an effort may be "" (the model's own default)."""
    data = _message(body, MAX_BRAIN_BYTES, {"family", "effort", "menu"})
    family, effort, menu = data["family"], data["effort"], data["menu"]
    _check(type(menu) is dict and all(type(v) is list for v in menu.values()), "menu")
    words = [family, *menu, *(e for v in menu.values() for e in v), *([] if effort == "" else [effort])]
    _check(all(type(w) is str and _BRAIN_WORD.fullmatch(w) for w in words), "word")
    return {"family": family, "effort": effort, "menu": menu}


@_public
def encode_brain(pick):
    """The bytes decode_brain reads (server side); it refuses what the window would refuse."""
    out = _dumps({"wire": WIRE, "family": pick["family"], "effort": pick["effort"], "menu": pick["menu"]})
    decode_brain(out)
    return out


@_public
def without_pictures(view):
    """The view for a window that does not send VIEW_PICTURES_HEADER: it would refuse a row with a new field."""
    rows = tuple(port.Row(**{**_record(r), "as_picture": False}) if r.as_picture is True else r for r in view.rows)
    return port.ViewModel(**{**_record(view), "rows": rows})


@_public
def encode_view(boot, version, view, waits=True, sends=True, starts=True):
    """Canonical view envelope; WireError("too_large") past MAX_VIEW_BYTES (server answers 500)."""
    _check(type(view) is port.ViewModel and type(view.rows) is tuple and type(view.open_cards) is frozenset, "view")
    _check(all(type(r) is port.Row and type(r.chips) is tuple and type(r.failed) is bool for r in view.rows), "view")
    _check(all(type(r.as_picture) is bool for r in view.rows), "view")  # ASIMAGE2: 1 == True would hide a non-bool
    _check(all(type(c) is port.Chip for r in view.rows for c in r.chips), "view")
    _check(type(view.draft_chips) is tuple and all(type(c) is port.Chip for c in view.draft_chips), "view")
    _check(type(view.transcripts) is tuple and all(type(t) is port.Transcript for t in view.transcripts), "view")
    _check(all(canonical(getattr(view, name)) for name, canonical in _PANES), "view")
    _check(all(type(getattr(view, name)) is bool for name in _FLAGS), "view")  # 0 == False would hide a non-bool
    _check(port.is_canonical_speech(view.speech), "view")  # SPEAKPORT1: None or the speech shape
    _check(port.is_canonical_conveyor_requests(view.conveyor_requests), "view")  # FACECONVCTL1
    _check(port.is_canonical_proposals(view.proposals), "view")  # REMAININGADD1
    _check(port.is_canonical_remaining_ids(view.remaining_ids), "view")  # REMAININGADD1Q
    _check(port.is_canonical_job_detail(view.job_detail, view.jobs), "view")  # AC3PORT1
    _check(port.is_canonical_warm(view.warm), "view")  # E1SHOW1: None is omitted below, likewise
    _check(port.is_canonical_alert(view.alert), "view")  # E3PORT1: likewise
    _check(port.is_canonical_holo(view.holo), "view")  # E2WIRE1: likewise
    _check(_folded(view.folded), "view")  # FACECILA4C: 0 is omitted below, so the newest view's bytes stay as before
    _check(_folded(view.newer), "view")  # FACECILA4D K72: likewise
    _check(port.is_waiting(view.waiting), "view")  # TURNQUEUE1R: 0 is omitted below, likewise
    _check(port.is_sent_ids(view.sent_ids), "view")  # NITROONCE1FIX: None is omitted below, likewise
    data = _record(view)
    for name, value in port.ViewModel._defaults.items():
        if name in _OPTIONAL and name != "transcripts" and data[name] == value:
            del data[name]  # omitted at the default: views without pane data stay byte-identical
    data["transcripts"] = [_record(t) for t in view.transcripts]
    if not data["transcripts"]:
        del data["transcripts"]  # omitted when empty: views without transcripts stay byte-identical
    if view.draft_chips:
        data["draft_chips"] = [_chip_data(c) for c in view.draft_chips]
    if view.conveyor_requests:
        data["conveyor_requests"] = [dict(r) for r in view.conveyor_requests]
    if view.proposals:
        data["proposals"] = [dict(p) for p in view.proposals]  # REMAININGADD1: omitted when empty
    if view.remaining_ids:
        data["remaining_ids"] = list(view.remaining_ids)  # REMAININGADD1Q: omitted when empty (old service)
    if view.job_detail:
        data["job_detail"] = [dict(r) for r in view.job_detail]  # AC3PORT1: omitted when empty
    data["rows"] = [_row_data(r) for r in view.rows]
    data["open_cards"] = sorted(view.open_cards)
    if not waits:
        data.pop("waiting", None)  # TURNLANE1FIX F7: only a window that sends VIEW_WAITS_HEADER reads the field
    if view.sent_ids is not None:
        data["sent_ids"] = list(view.sent_ids)  # NITROONCE1FIX: written even when empty: it says the service tells them
    if not sends:
        data.pop("sent_ids", None)  # only a window that sends VIEW_SENDS_HEADER reads the field
    if not starts:
        data.pop("can_start", None)  # OWNWIN1: only this PC's own window that sends VIEW_STARTS_HEADER gets the field
    out = _dumps({"wire": WIRE, "boot": boot, "version": version, "view": data})
    back = decode_view(out)  # the server never sends what a window refuses
    _check(back[:2] == (boot, version) and all(
        getattr(back[2], n) == getattr(view, n) for n in port.ViewModel.__slots__
        if (waits or n != "waiting") and (sends or n != "sent_ids") and (starts or n != "can_start")), "view")
    return out


@_public
def parse_view_query(query):
    """(since, boot or None) from a GET /view query string, or WireError("query")."""
    _check(type(query) is str, "query")
    found = {}
    for part in query.split("&"):
        match = _QUERY_RE.fullmatch(part)
        _check(match is not None and match[1] not in found, "query")
        found[match[1]] = match[2]
    since = found.get("since")
    _check(since is not None and _SINCE_RE.fullmatch(since) and int(since) <= MAX_INT, "query")
    return int(since), found.get("boot")


@_public
def decode_command(body):
    """Command from request bytes, shape only (the server runs port.validate next), or WireError (400)."""
    data = _message(body, MAX_COMMAND_BYTES, {"name", "fields"})
    name, fields = data["name"], data["fields"]
    _check(_one(name, tuple(port.COMMANDS)), "name")
    _check(type(fields) is dict and set(fields) == set(port.given_fields(name, fields)), "fields")
    _check("send_id" not in fields or port._blob_id(fields["send_id"]), "fields")  # NITROONCE1: absent = no id
    _check(all(type(v) is str or (f in ("entry_id", "n") and type(v) is int) for f, v in fields.items() if f != "index"), "fields")
    _check("index" not in fields or type(fields["index"]) is int, "fields")  # CHATFILEGATE1: never a bool, never a string
    _check(name != "conveyor_control" or (type(fields["n"]) is int and 0 <= fields["n"] <= port.LANES_MAX and type(fields["slice"]) is str
                                         and len(fields["slice"]) <= 64 and set(fields["slice"]) <= port._SLICE_CHARS), "fields")
    try:
        return port.Command(name, **fields)
    except TypeError:
        raise WireError("fields") from None


@_public
def encode_command(command):
    """Canonical request bytes for one port Command (window side)."""
    _check(type(command) is port.Command and _one(command.name, tuple(port.COMMANDS)), "command")
    fields = port.command_fields(command)
    out = _dumps({"wire": WIRE, "name": command.name, "fields": fields})
    _check(decode_command(out) == command, "command")
    return out


def _result(value):
    return (
        type(value) is dict and set(value) == {"code", "expires_in"}
        and type(value["code"]) is str and _CODE_RE.fullmatch(value["code"]) is not None
        and type(value["expires_in"]) is int and 1 <= value["expires_in"] <= 300
    )


@_public
def encode_command_response(outcome, origin, name, result=None):
    """200 body for a validated Command or a Refusal; result only for a local pair_code or a send_text turn (K74)."""
    if type(outcome) is port.Refusal:
        return _refused_body(outcome)
    _check(type(outcome) is port.Command, "outcome")
    data = {"wire": WIRE, "ok": True}
    if _one(origin, ("local",)) and _one(name, ("pair_code",)) and result is not None:
        _check(_result(result), "bad_result")
        data["result"] = {"code": result["code"], "expires_in": result["expires_in"]}
    elif _one(name, ("send_text",)) and result is not None:
        _check(_turn(result), "bad_result")
        data["result"] = {"turn": result["turn"]}
    return _dumps(data)


@_public
def decode_command_response(body, pair_code=False, send_text=False):
    """(Refusal, None), (None, None) or (None, result); a result only for a pair_code or (K74) a send_text turn."""
    data = _message(body, MAX_COMMAND_BYTES, {"refused"}, {"ok"}, {"ok", "result"})
    if "refused" in data:
        return _refused(data), None
    _check(data["ok"] is True, "shape")
    if "result" not in data:
        return None, None
    _check((pair_code is True and _result(data["result"])) or (send_text is True and _turn(data["result"])), "bad_result")
    return None, data["result"]


def _header(headers, wanted, reason):
    # isascii first: str.lower maps lookalikes (Kelvin sign U+212A -> "k") onto ASCII header names
    found = [v for k, v in headers.items() if type(k) is str and k.isascii() and k.lower() == wanted]
    _check(len(found) <= 1, reason)  # two spellings (or a repeated header) are ambiguous: refuse
    return found[0] if found else None


@_public
def decode_blob_headers(headers, query=""):
    """(kind, name) from blob upload headers (any mapping with .items(); names match ASCII-case-insensitively), or WireError."""
    _check(type(query) is str and query == "", "query")
    kind, raw = _header(headers, "x-face-kind", "kind"), _header(headers, "x-face-name", "name")
    _check(_one(kind, BLOB_KINDS), "kind")
    _check(type(raw) is str and _NAME_RE.fullmatch(raw) is not None, "name")
    try:
        name = _HEX_RE.sub(lambda m: bytes.fromhex(m[1].decode("ascii")), raw.encode("ascii")).decode("utf-8")
    except UnicodeDecodeError:
        raise WireError("name") from None
    ok = (
        len(name) <= MAX_NAME_CHARS and _shown(name, MAX_NAME_CHARS, False)
        and not any(c in name for c in "/\\:") and name.strip(" .") != ""
    )
    _check(ok, "name")
    return kind, name


@_public
def encode_blob_headers(kind, name):
    """{"X-Face-Kind", "X-Face-Name"} for one blob upload (window side)."""
    raw = "".join(chr(b) if b in _SAFE else f"%{b:02X}" for b in name.encode("utf-8"))
    headers = {"X-Face-Kind": kind, "X-Face-Name": raw}
    _check(decode_blob_headers(headers) == (kind, name), "name")
    return headers


@_public
def encode_blob_response(outcome):
    """Body for a stored blob id or a Refusal."""
    if type(outcome) is port.Refusal:
        return _refused_body(outcome)
    _check(_id(outcome), "id")
    return _dumps({"wire": WIRE, "id": outcome})


@_public
def decode_blob_response(body):
    """(Refusal, None) or (None, blob id)."""
    data = _message(body, MAX_COMMAND_BYTES, {"refused"}, {"id"})
    if "refused" in data:
        return _refused(data), None
    _check(_id(data["id"]), "id")
    return None, data["id"]


def _pair_request(code, name):
    ok = type(code) is str and _CODE_RE.fullmatch(code) and _shown(name, port.MAX_LABEL_CHARS, False)
    _check(ok and name.strip() != "", "pair")


@_public
def decode_pair_request(body):
    """(code, name) from a pair request, or WireError (server answers 401, empty body)."""
    data = _message(body, MAX_COMMAND_BYTES, {"code", "name"})
    _pair_request(data["code"], data["name"])
    return data["code"], data["name"]


@_public
def encode_pair_request(code, name):
    """Pair request bytes (window side)."""
    _pair_request(code, name)
    return _dumps({"wire": WIRE, "code": code, "name": name})


@_public
def decode_pair_response(body):
    """(device_id, key) from a pair response, or WireError."""
    data = _message(body, MAX_COMMAND_BYTES, {"device_id", "key"})
    _check(_id(data["device_id"]) and _id(data["key"]), "pair")
    return data["device_id"], data["key"]


@_public
def encode_pair_response(device_id, key):
    """Pair response bytes (server side)."""
    _check(_id(device_id) and _id(key), "pair")
    return _dumps({"wire": WIRE, "device_id": device_id, "key": key})


@_public
def decode_pair_locked(body):
    """NITROONCE1: whole minutes until this address may pair again, from a 429 pair response, or WireError."""
    data = _message(body, MAX_COMMAND_BYTES, {"locked"})
    _check(type(data["locked"]) is int and 1 <= data["locked"] <= MAX_LOCK_MINUTES, "locked")
    return data["locked"]


@_public
def encode_pair_locked(minutes):
    """429 pair response bytes (server side); it says nothing about the code that was sent."""
    out = _dumps({"wire": WIRE, "locked": minutes})
    decode_pair_locked(out)
    return out
