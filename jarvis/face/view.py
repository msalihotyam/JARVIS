"""FACEVIEW1: FaceView, the window's one QML adapter (the context object `face`).

It turns the port view model, md_blocks blocks, the tokens and the composer machine into
Qt properties and a list model, and forwards user actions to an injected service with the
port shape: view() -> ViewModel and send(command_dict) -> Command | Refusal. Nothing that
the service does (raise, stall past the limit, None, a Refusal, a wrong type) crosses into
Qt: the link turns unreachable, the rows keep their last good content and Send is disabled.
"""

import math

from PySide6.QtCore import (QAbstractListModel, QByteArray, QModelIndex, QObject, Property, QSize, Qt,
                            QThreadPool, QTimer, QUrl, QUuid, Signal, Slot)
from PySide6.QtQml import qmlRegisterSingletonType

from jarvis.face import (board_view, card_view, composer, md_blocks, notice_view, port, pair_form, pair_show,
                         remaining, status_word, tokens, topics_view, dict_bind, talk_flow, draft_split,
                         speak_player, speak_out_qt, dictate3)

# ASTRA1AR: `import JarvisFace 1.0` gives Theme, the Astra palette read from face.tokens (no value of its own).
qmlRegisterSingletonType(QUrl.fromLocalFile(__file__).resolved(QUrl("qml/Theme.qml")), "JarvisFace", 1, 0, "Theme")

ROLES = ("entryId", "kind", "who", "sourceLabel", "time", "voiceSeconds", "readMinutes", "blocks", "cardId", "chips",
         "system")
ROW_CAP = 500  # rows beyond this fold into one "earlier" row at the top
EARLIER_ID = "\x00earlier"  # a real row with this id is dropped: keys stay unique
TIMEOUT_SECONDS = 5.0
FIRST_WAIT = 50  # FIRSTANSWIRE1: turns waiting for their first text, no more than the clock keeps
NO_ENGINE_HINT = "Dikte motoru kurulu değil"  # DICTAVAIL1: the dimmed Konuş control's tooltip / accessible hint
SHOT_QUESTION = "Ekranda Dora var gibi, göndereyim mi?"  # DORASHOT2
PANE_TICK_MS = 30_000  # age labels only; the timer never calls the service
WATCH_TICK_MS = 250  # FACEREFRESH1: one cached view read per tick; a pull only when it changed (<= 1 s to show)
_UNSEEN = object()  # the watch marker no read equals: the next tick pulls
PANE_TABS = ("kalanlar", "konveyor")
STATE_LABELS = {"verified": "doğrulandı", "unverified": "üretildi, doğrulanmadı", "": "bilinmiyor"}  # XLSXLABEL1
CARD_CAP = 50  # face.cards keeps the newest cards by the view model's order
DRAFT_CAP = 4  # K36: a draft holds at most this many attachments; attachAvailable is False from here on
PAIR_TIMEOUT_MS = 30_000
CODE_TICK_MS = 1_000
LOCAL_ADDRESS = "127.0.0.1"  # net_client._LOOPBACK, compared as the exact string (not 127.0.0.0/8)
SERVICE_PROBE_MS = 5_000  # LOCALOFF1: a loopback link down this long reads as "service off"
SERVICE_FAIL = "servis başlamadı"  # LOCALOFF1: the starter gave no text of its own
# connect.UnpairedService.pair's Refusal reasons -> pair_form outcomes; any other reason or answer is "error"
PAIR_OUTCOMES = {"unpaired": "unpaired", "failed": "unreachable", "unavailable": "unreachable",
                 "unreachable": "unreachable", "wire_version": "wire_version"}
PAGE_COMMANDS = ("show_older", "show_newest", "topic_open", "transcript_clear")  # they change which rows are shown
LINK_RETRY = "retry:link"  # NITROONCE1: the link notice's "Yeniden dene"
WORDS_PER_MINUTE, READ_AFTER_WORDS = 200, 120
# Sistem rows show as jarvis; the "system" role (also set for an unknown speaker) keeps them from being a reply
WHO = {"Salih": "salih", "JARVIS": "jarvis", "Sistem": "jarvis"}
_EMPTY_BLOCK = {"t": "p", "level": 0, "spans": [], "items": [], "head": [], "rows": [], "align": [],
                "lang": "", "text": ""}


def _spans(inlines):
    out = []
    for x in inlines:
        href = x.href if x.kind in ("link", "image") and x.href.startswith(("http://", "https://")) else ""
        out.append({"s": x.text, "b": x.kind == "bold", "i": x.kind == "italic", "c": x.kind == "code",
                    "href": href})
    return out


def _item(item):
    spans = _spans(item.inlines)
    kids = [_spans(k.inlines) for lst in item.lists for k in lst.items]
    return {"spans": spans, "items": kids} if kids else spans


def _block(b):
    out = dict(_EMPTY_BLOCK)
    if b.kind == "heading":
        out.update(t="h", level=b.level, spans=_spans(b.inlines))
    elif b.kind == "list":
        out.update(t="ol" if b.ordered else "ul", items=[_item(i) for i in b.items])
    elif b.kind == "table":
        out.update(t="table", head=[_spans(c) for c in b.header], rows=[[_spans(c) for c in r] for r in b.rows],
                   align=[a if a in ("center", "right") else "left" for a in b.align])
    elif b.kind == "code":
        out.update(t="code", lang=b.language, text=b.text)
    elif b.kind == "quote":
        out.update(t="note", spans=_spans(b.inlines), text=b.note)
    elif b.kind == "rule":
        out.update(t="rule")
    elif b.kind == "chart":  # CHARTFENCE1: already validated by md_blocks
        out.update(t="chart", type=b.chart, title=b.title, labels=list(b.labels),
                   series=[{"name": n, "values": list(v)} for n, v in b.series])
        # CHARTPOL1: optional keys only when present, so an old 4-key block's row stays byte-identical
        out.update({k: v for k, v in (("headline", b.headline), ("delta", b.delta)) if v is not None})
        out.update({k: v for k, v in (("range_label", b.range_label), ("unit", b.unit)) if v})
    else:
        out.update(spans=_spans(b.inlines))
    return out


def _plain(t, text):
    return dict(_EMPTY_BLOCK, t=t, spans=[{"s": text, "b": False, "i": False, "c": False, "href": ""}])


def blocks_of(who, text):
    """Salih's leading "> " lines form a single note. Only JARVIS text goes through md_blocks.

    Keep the note label empty so a quoted "[!WARNING]" stays literal.
    """
    if who == "salih":
        lines = text.split("\n") if type(text) is str else []
        n = next((i for i, line in enumerate(lines) if not line.startswith("> ")), len(lines))
        if n == 0:
            return [_plain("p", text)]
        rest = "\n".join(lines[n:]).lstrip("\r\n")
        return [_plain("note", "\n".join(line[2:] for line in lines[:n]))] + ([_plain("p", rest)] if rest else [])
    return [_block(b) for b in md_blocks.parse(text[:md_blocks.MAX_INPUT_CHARS]).blocks]


def _valid(row):
    """The cheap shape check row_dict needs: an exact port Row with str fields and not the earlier id."""
    return type(row) is port.Row and row.entry_id != EARLIER_ID and all(
        type(getattr(row, f)) is str for f in ("entry_id", "kind", "who", "label", "text", "time"))


def chip_dict(c):
    """A port Chip as a QML chip map: never a path, blob id or digest; an unknown origin / phone state reads "".

    Never raises: anything but an exact port Chip gives None, and an unset slot reads "".
    """
    if type(c) is not port.Chip:
        return None
    name, size, kind, att, origin, phone, state = (getattr(c, f, "") for f in port.Chip.__slots__)

    def one_of(v, allowed):
        return v if type(v) is str and v in allowed else ""
    shown = {"name": name, "size": size, "kind": kind, "attachmentId": att if port.is_attachment_id(att) else "",
             "origin": one_of(origin, port.CHIP_ORIGINS), "phone": one_of(phone, port.PHONE_STATES)}
    made = all(type(v) is str for v in (kind, att, origin)) and (kind, att, origin) == ("file", "", "")
    if made and port.is_workbook(name):
        shown["stateLabel"] = STATE_LABELS[one_of(state, port.CHIP_STATES)]  # XLSXLABEL1: a workbook JARVIS made
    return shown


def _marker(vm):
    """What the watch tick compares: a ViewModel by value (local builds a new one per call), else type and reason."""
    if type(vm) is port.ViewModel:
        return vm
    try:
        return type(vm), getattr(vm, "reason", None), getattr(vm, "args", None)
    except Exception:
        return (type(vm),)


def row_dict(row):
    """A port Row as the face.rows roles, or None for a malformed record.

    Entry ids are str-only here: an int id (port accepts one) is dropped, since str(7) would alias the id "7".
    """
    if not _valid(row):
        return None
    who = WHO.get(row.who, "jarvis")
    words = len(row.text.split()) if who == "jarvis" else 0
    chips = [chip_dict(c) for c in row.chips if type(c) is port.Chip] if type(row.chips) in (tuple, list) else []
    blocks = blocks_of(who, row.text)
    if row.as_picture is True:                          # ASIMAGE2: he asked for a picture, so its tables and charts are drawn still
        blocks = [{**b, "asPicture": True} if b["t"] in ("table", "chart") else b for b in blocks]
    return {"entryId": row.entry_id, "kind": row.kind, "who": who, "sourceLabel": row.label, "time": row.time,
            "voiceSeconds": -1, "readMinutes": math.ceil(words / WORDS_PER_MINUTE) if words > READ_AFTER_WORDS else 0,
            "blocks": blocks, "cardId": row.card_id if type(row.card_id) is str else "",
            "chips": chips, "system": row.who not in ("Salih", "JARVIS")}


def fold(records, convert, cap=ROW_CAP):
    """Row dicts, at most cap: over it, one leading "earlier" row (readMinutes = how many hidden, time = first – last).

    Hidden records are never converted, so a long history costs only the shown rows. Malformed records are
    dropped before counting, so they never push valid rows into the fold or into readMinutes.
    """
    records = [r for r in records if _valid(r)]
    if len(records) <= cap:
        return [d for d in map(convert, records) if d is not None]
    hidden = records[:len(records) - cap + 1]
    earlier = {"entryId": EARLIER_ID, "kind": "earlier", "who": "jarvis", "sourceLabel": "",
               "time": f"{hidden[0].time} – {hidden[-1].time}", "voiceSeconds": -1,
               "readMinutes": len(hidden), "blocks": [], "cardId": "", "chips": [], "system": True}
    return [earlier] + [d for d in map(convert, records[len(hidden):]) if d is not None]


class Rows(QAbstractListModel):
    """face.rows: diff-applied; an unchanged row keeps its dict and emits nothing, never a reset."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.rows = []

    def roleNames(self):
        return {Qt.ItemDataRole.UserRole + 1 + i: QByteArray(n.encode()) for i, n in enumerate(ROLES)}

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        r, k = index.row(), int(role) - int(Qt.ItemDataRole.UserRole) - 1
        if not index.isValid() or not 0 <= r < len(self.rows) or not 0 <= k < len(ROLES):
            return None
        return self.rows[r][ROLES[k]]

    def _remove(self, i, j):
        self.beginRemoveRows(QModelIndex(), i, j - 1)
        del self.rows[i:j]
        self.endRemoveRows()

    def apply(self, new):
        """Remove runs of gone rows, insert runs of fresh ones, replace changed ones: survivors keep their slot."""
        want, i = {d["entryId"] for d in new}, 0
        while i < len(self.rows):
            j = i
            while j < len(self.rows) and self.rows[j]["entryId"] not in want:
                j += 1
            if j > i:
                self._remove(i, j)
            else:
                i += 1
        left, i = {d["entryId"] for d in self.rows}, 0  # ids still waiting in self.rows[i:]
        while i < len(new):
            row = new[i]
            if i < len(self.rows) and self.rows[i]["entryId"] == row["entryId"]:
                left.discard(row["entryId"])
                if self.rows[i] is not row and self.rows[i] != row:
                    self.rows[i] = row
                    at = self.index(i, 0)
                    self.dataChanged.emit(at, at)
                i += 1
            elif row["entryId"] in left:  # moved up: the row standing here goes, it comes back as fresh
                left.discard(self.rows[i]["entryId"])
                self._remove(i, i + 1)
            else:
                j = i
                while j < len(new) and new[j]["entryId"] not in left:
                    j += 1
                self.beginInsertRows(QModelIndex(), i, j - 1)
                self.rows[i:i] = new[i:j]
                self.endInsertRows()
                i = j


_FORMULA = ("=", "+", "-", "@", "＝", "＋", "－", "＠")


_SPLIT = (",", ";", "\t", "\r", "\n")   # a reader may split a quoted cell at any of these (Excel with a ";" list separator)


def _lead(text):
    """The text past leading spaces and quotes."""
    while text[:1].isspace() or text[:1] in ('"', "'"):
        text = text[1:]
    return text


def _csv_piece(piece):
    """One piece of a cell: past spaces and quotes, a formula start gets a leading '."""
    return "'" + piece if _lead(piece)[:1] in _FORMULA else piece


def _csv_safe(cell):
    """FACEEXPORT1FIX3 CDX F1: every piece of a cell, the first and each after a separator in _SPLIT, is made safe."""
    s = _lead(cell)
    body = (s[1:] if s[:1] in ("+", "-") else s).rstrip()
    if body and any(c in "0123456789" for c in body) and all(c in "0123456789.,%" for c in body):
        return cell   # a whole-cell signed number stays; a number piece does not ("x;-1,1+SUM(1)&" on a "," decimal)
    pieces, start = [], 0
    for i, c in enumerate(cell):
        if c in _SPLIT:
            pieces.append(_csv_piece(cell[start:i]) + c)
            start = i + 1
    return "".join(pieces) + _csv_piece(cell[start:])


def _tab_cell(cell):
    """BLOCKVIEW1: one cell of a tab-separated copy: guarded as in the csv, then no character left that ends it early."""
    out = " ".join(_csv_safe(cell).replace("\t", " ").splitlines())
    return '"' + out.replace('"', '""') + '"' if out[:1] == '"' else out   # a leading quote would swallow the next cells


def _file_name(title):
    """BLOCKPNG1: a chart title as a Windows file name without an ending, or "" when nothing usable is left."""
    out = "".join(c for c in title if c.isprintable() and c not in '<>:"/\\|?*')[:80].strip(" .")
    device = out.split(".")[0].rstrip().upper()         # CON, COM1.x: Windows takes these as devices
    return "" if device in ("CON", "PRN", "AUX", "NUL") or (device[:3] in ("COM", "LPT") and len(device) == 4) else out


def _tab_number(value):
    """A chart value with the decimal comma the chart shows and no grouping; never in exponent form; a null is an empty cell."""
    if value is None:
        return ""
    digits, _, power = repr(value).partition("e")
    whole, _, rest = digits.lstrip("-").partition(".")
    power = int(power or 0)
    whole, rest = whole.rjust(1 - power, "0"), rest.ljust(power, "0")      # the point then moves inside the digits
    at = len(whole) + power
    whole, rest = (whole + rest)[:at], (whole + rest)[at:].rstrip("0")
    return ("-" if digits[0] == "-" else "") + (whole.lstrip("0") or "0") + ("," + rest if rest else "")


def _command(effect):
    """A composer Effect as a port command dict (attachments go through attachScreenshot and detach, not here)."""
    if effect.name == composer.SEND_TEXT:
        return {"name": "send_text", "text": effect.value[0]}
    if effect.name == composer.SET_MODE:
        return {"name": "set_mode", "mode": effect.value}
    return {"name": effect.name}


def _takes_device(service):
    """ATTINTAKE1SFIX F4: True when service.view takes a positional device argument (old fakes take none), read
    from its code object (view.py's import set is closed: no inspect); no code object (C builtin, partial,
    mock) = the old no-argument call. Never raises."""
    try:
        view = service.view
        code = view.__code__
        positional = code.co_argcount - (getattr(view, "__self__", None) is not None)
        return positional >= 1 or bool(code.co_flags & 0x04)  # 0x04: CO_VARARGS (*args)
    except Exception:
        return False


def _wire_reason(failure):
    """"wire_version" or "unpaired" when a service failure (a Refusal or a raise) carried that reason, else ""."""
    try:
        why = (failure.reason if type(failure) is port.Refusal
               else failure.args[0] if isinstance(failure, Exception) and failure.args else None)
        return why if type(why) is str and why in ("wire_version", "unpaired") else ""
    except Exception:
        return ""


# NITROWORD1: one sentence beside status_word's word; the key is what net_client says of the older build
_VERSION_HINTS = {"here": "Bu bilgisayardaki JARVIS daha eski; Predator'daki sürüme güncelle.",
                  "there": "Predator'daki JARVIS daha eski; onu bu bilgisayardaki sürüme güncelle.",
                  "": "JARVIS sürümleri farklı; iki bilgisayarı aynı sürüme getir."}
_SAME_PC_HINT = "Pencere ile servisin sürümü farklı; JARVIS'i kapatıp yeniden aç."
_UNPAIRED_HINT = "Predator bu pencerenin eşleştirmesini kabul etmiyor; yeniden eşleştirmek gerekiyor."


def _older(failure):
    """Which PC has the older build, as net_client's second arg says it: "here", "there" or ""."""
    args = failure.args if isinstance(failure, Exception) else ()
    return args[1] if type(args) is tuple and len(args) == 2 and type(args[1]) is str and args[1] in _VERSION_HINTS else ""


def _py_index(text, units):
    """A Python index for a UTF-16 offset (TextEdit's unit), clamped to the text; inside a surrogate pair it floors."""
    for i, ch in enumerate(text):
        units -= 2 if ord(ch) > 0xFFFF else 1
        if units < 0:
            return i
    return len(text)


def _detail_map(vm):
    """AC3UI1: job id -> the four texts its row shows; a job_detail the port would not send counts as none."""
    rows = getattr(vm, "job_detail", ())
    if not port.is_canonical_job_detail(rows, getattr(vm, "jobs", None)):
        return {}
    return {row["id"]: {key: row[key] for key in ("step", "next", "blocked", "preview")} for row in rows}


def _warm_map(vm, link):
    """E1SHOW1: {on, minutes} for the header chip; {} (no chip) without a source, a good value or a live link."""
    warm = getattr(vm, "warm", None)
    if link != "ok" or warm is None or not port.is_canonical_warm(warm):  # minutes of a lost link are stale
        return {}
    return dict(warm)


def _alert_map(vm, can_see):
    """E3VIEW1: {id, text, step, canSee} of the one alert the service shows; {} (no strip) without a good one.
    A lost link keeps the text (nobody has said "Gördüm"); only the button goes with canSee."""
    alert = getattr(vm, "alert", None)
    if alert is None or not port.is_canonical_alert(alert):
        return {}
    return {"id": alert["id"], "text": alert["text"], "step": alert["step"], "canSee": can_see is True}


_HOLO_ROWS, _HOLO_COLUMNS = 500, 50  # E2WIRE1: what of a table reaches QML


def _holo_map(vm, can_close):
    """E2WIRE1: the open card as HoloCard.qml reads it; {} (no card) without a good one or where it cannot be closed."""
    holo = getattr(vm, "holo", None)
    if can_close is not True or holo is None or not port.is_canonical_holo(holo):
        return {}
    if holo["kind"] == "table":
        import csv  # noqa: PLC0415 - local, the module keeps its three import lines
        import io  # noqa: PLC0415
        try:
            rows = list(csv.reader(io.StringIO(holo["text"], newline=""), strict=True))
        except csv.Error:
            rows = []
        rows = [row for row in rows if any(cell.strip() for cell in row)]  # HoloCard.qml draws no blank row
        if rows:
            shown = [row if len(row) <= _HOLO_COLUMNS else row[:_HOLO_COLUMNS - 1] + ["…"] for row in rows[:_HOLO_ROWS]]
            if len(rows) > _HOLO_ROWS:
                shown.append([f"… {len(rows) - _HOLO_ROWS} satır daha"])
            return {"kind": "table", "title": holo["title"], "rows": shown}
    return {"kind": "text", "title": holo["title"], "text": holo["text"]}  # a broken table still shows, so it can be closed


_BRAIN_FAMILIES = ("fable", "opus", "sonnet", "haiku")  # BRAINPICK3B: the closed lists, in the order the menu shows
_BRAIN_EFFORTS = ("low", "medium", "high", "xhigh", "max")


def _brain_map(raw, shown):
    """BRAINPICK3B: {family, effort, menu} for the header chip, or {} (no chip).

    A piece of the wrong type closes the whole record; a name outside the closed lists is only not offered.
    An effort of "" is the model's own default: the single choice of a family without an effort setting."""
    if shown is not True or type(raw) is not dict:
        return {}
    family, effort, menu = raw.get("family"), raw.get("effort"), raw.get("menu")
    if type(family) is not str or type(effort) is not str or type(menu) is not dict:
        return {}
    if family not in _BRAIN_FAMILIES or effort not in ("",) + _BRAIN_EFFORTS:
        return {}
    rows = []
    for name in _BRAIN_FAMILIES:
        if name not in menu:
            continue
        efforts = menu[name]
        if type(efforts) not in (tuple, list) or any(type(e) is not str for e in efforts):
            return {}
        offered = [e for e in _BRAIN_EFFORTS if e in efforts] if efforts else [""]
        if offered:
            rows.append({"family": name, "efforts": offered})
    return {"family": family, "effort": effort, "menu": rows}


class FaceView(QObject):
    """The context object `face`. Every public method returns; failures land in last_refusal."""

    linkChanged = Signal()
    composerChanged = Signal()
    lastRefusalChanged = Signal()
    statusChanged = Signal()
    paneChanged = Signal()
    boardChanged = Signal()
    conveyorChanged = Signal()  # FACECONVCTL1: the Konveyor control strip
    _conveyor = board_view.controls(None, 0)  # replaced, never mutated
    remainingChanged = Signal()
    proposalsChanged = Signal()  # REMAININGADD1Q: the Öneriler strip
    remainingNoticeChanged = Signal()  # REMAININGADD1Q: the last Kalanlar edit notice
    topicsChanged = Signal()
    cardsChanged = Signal()
    noticesChanged = Signal()
    flagsChanged = Signal()  # topicSwitchAvailable / recapAvailable
    dictChanged = Signal()  # talkAvailable / levels
    ringChanged = Signal()
    linkRequested = Signal(str)  # http(s) only; this object opens nothing
    stillMade = Signal(str, int)  # ASIMAGE2: stillOf of this block has a new answer
    copyRequested = Signal(str)  # a known turn's text; the shell copies it, this object writes nowhere
    exportChanged = Signal()     # FACEEXPORT1: setConnection decides whether this window may save a file
    pictureChanged = Signal()    # BLOCKPNG1: a picture of a block is being made or waits for its file name
    pictureReady = Signal(str, str)     # the name to offer and the kind ("png" or "jpg")
    pictureFailed = Signal(str)  # one short sentence
    _pictureMade = Signal(object, object)   # the worker's answer: its job and the bytes, or None
    pairChanged = Signal()
    pairCodeChanged = Signal()
    paired = Signal()  # once, when a pairing answer "ok" moves face.pair to done
    settingsChanged = Signal()  # SETTINGS1
    _pairDone = Signal(str)  # worker -> Qt thread (queued): the mapped outcome, never the code
    serviceChanged = Signal()  # LOCALOFF1: the service-off screen, its note or its starting flag changed
    _serviceDone = Signal(str)  # worker -> Qt thread (queued): "" once the service answers, else the failure text
    draftChipsChanged = Signal()
    attachAvailableChanged = Signal()
    fileAttachAvailableChanged = Signal()  # FILEATT1
    phoneReadyChanged = Signal()
    startAvailableChanged = Signal()  # AC2VIEW1
    foldedChanged = Signal()  # FACECILA4C
    _folded = 0  # FACECILA4C: rows above the paged window
    newerChanged = Signal()  # FACECILA4D K72
    _newer = 0  # FACECILA4D K72: rows below the paged window; 0 is the newest page
    answerIdChanged = Signal()  # FACECILA4D K74
    _answer_id = ""  # FACECILA4D K74: the reply row bound to the turn this device last sent
    shotBusyChanged = Signal()
    shotQuestionChanged = Signal()  # DORASHOT2
    jobsChanged = Signal()  # FACEJOBS1
    jobDetailChanged = Signal()  # AC3UI1
    warmChanged = Signal()  # E1SHOW1
    alertChanged = Signal()  # E3VIEW1
    holoViewChanged = Signal()  # E2WIRE1
    brainChanged = Signal()  # BRAINPICK3B
    brainNoticeChanged = Signal()  # BRAINPICK3B
    speechChanged = Signal()  # FACESPEAKBIND1A2
    speakingChanged = Signal()
    outputAvailableChanged = Signal()  # CHATFILEUI1
    outputNoticeChanged = Signal()
    outputOpenRequested = Signal(str, int)  # to the shell: the reply row's id and the chip's index, never a name or path
    outputSaveRequested = Signal(str, int)
    outputPlaceRequested = Signal(str, int)  # V2OUTPLACE1: "Klasörde göster"; the same two, never a folder
    outputPicturesChanged = Signal()  # CHATFILEWIRE1
    outputPictureRequested = Signal(str, int)  # to the shell, like the two above: a drawing for a row on the screen
    _asideDone = Signal(object)  # worker -> Qt thread (queued): the finishing call of runAside
    _shoot = Signal()  # queued to _take: one later call on the UI thread
    _shotYes = Signal()  # queued to _send_shot
    _stopOwed = Signal(int, object)  # queued to _stop_job: the service's stop leaves after the press handler

    def __init__(self, service, now, parent=None, *, shooter=None, speech_out=None, wall=None, first=None):
        super().__init__(parent)
        self._service, self._now = service, now
        self._wall = wall  # FACECONVCTL1TFIX2: epoch clock for request ages; now may be monotonic
        self._view_takes_device = _takes_device(service)  # ATTINTAKE1SFIX F4: decided once, a TypeError inside view is not swallowed
        self._tokens = tokens.as_qml_dict()
        self._rows = Rows(self)
        self._c = composer.Composer(link="unreachable")
        self._vm, self._link, self._t0 = None, "unknown", None
        self._cache, self._texts = {}, {}
        self._stills, self._still_jobs, self._live = {}, {}, {}   # ASIMAGE2: by (entry id, block index)
        self.last_refusal = None
        self._mode = self._address = self._reason = self._older = self._status_hint = ""  # setConnection and the last service failure
        self._status = {}
        self._pane, self._board, self._remaining, self._topics = {"tab": "kalanlar"}, {}, {}, {}
        self._jobs = {}  # FACEJOBS1: JOBVIEW1 output; {} draws no job section
        self._job_detail = {}  # AC3UI1: job id -> what its row shows; {} draws every row as before
        self._warm = {}  # E1SHOW1: {} draws no chip
        self._holo = {}  # E2WIRE1: {} draws no card
        self._holo_seen = (None, {})  # E2WIRE1: ((can close, card), its map); a card is parsed once
        self._alert = {}  # E3VIEW1: {} draws no strip
        self._brain = {}  # BRAINPICK3B: {} draws no chip
        self._brain_raw = None  # the service's last answer, never read on a watch tick
        self._brain_job, self._brain_again, self._brain_row = None, False, None  # the read in flight; ask once more; last row
        self._brain_notice = ""
        self._proposals, self._remaining_notice = [], ""  # REMAININGADD1Q: [] draws no strip, "" no notice
        self.unavailable = {"topicOpen": 0, "recap": 0}  # flag-off slot calls: counted, no Refusal
        self._flags = {"topic_switch": False, "recap": False}  # the last good ViewModel's two flags
        self._cards, self._inflight, self.card_basis_calls = {}, set(), 0  # cardBasis: K7, counted only
        self._notices, self.notice_action_calls = {}, 0  # noticeAction: no retry command in port, counted only
        self._timer = QTimer(self)  # a child: deleting this object stops it
        self._timer.setInterval(PANE_TICK_MS)
        self._timer.timeout.connect(self._update_panes)
        self._timer.start()
        self._form, self._pair_busy, self.pair_unavailable = pair_form.start(), False, 0  # busy until the worker returns
        self._pairDone.connect(self._pair_answer, Qt.ConnectionType.QueuedConnection)
        self._pair_timer = QTimer(self)  # no answer in PAIR_TIMEOUT_MS: Result("unreachable"); a later one is ignored
        self._pair_timer.setSingleShot(True)
        self._pair_timer.setInterval(PAIR_TIMEOUT_MS)
        self._pair_timer.timeout.connect(self._pair_timeout)
        self._shown, self._code_timer = None, QTimer(self)  # the code card; the timer runs only while it is visible
        self._code_timer.setInterval(CODE_TICK_MS)
        self._code_timer.timeout.connect(self._tick_code)
        self._dict, self._dict_service, self._cursor, self._levels, self._dict_last = None, False, None, [], None
        self._ring = "idle"  # face.ring: the view's ring, dictation's while it has one
        self._caret = None  # UTF-16 offset QML moves its caret to after a dictated insert
        self._press = None  # (time,) while a talk press is decided: the debounce uses the press's own time
        self._d3 = dictate3.Dictate3(lambda: self._press[0] if self._press else self._clock())  # DICTATE3A: the dictation key's start, stop and send
        self._shown_step = "idle"
        self._dict_timer = QTimer(self)  # 100 ms, re-pulls the view while dictation records, uploads or transcribes
        self._dict_timer.setInterval(100)
        self._dict_timer.timeout.connect(self.refresh)
        self._seen = _UNSEEN  # FACEREFRESH1: the marker of the view _pull last read
        self._watch_timer = QTimer(self)  # the long poll / local worker change the view off the Qt thread; this shows it
        self._watch_timer.setInterval(WATCH_TICK_MS)
        self._watch_timer.timeout.connect(self._watch)
        self._watch_timer.start()
        self._shooter, self._shot_busy = shooter, False  # an object with take() and busy; None: no screenshots
        self._shoot.connect(self._take, Qt.ConnectionType.QueuedConnection)
        self._shot_asks = False  # DORASHOT2: a finished screenshot waits in the shooter for the user's answer
        self._shot_closed = False  # the window was closed while a screenshot was being taken: no question for it
        self._shotYes.connect(self._send_shot, Qt.ConnectionType.QueuedConnection)
        self._speak_n = 0  # speak_requests sent: an owed stop from before a newer one is dropped
        self._stopOwed.connect(self._stop_job, Qt.ConnectionType.QueuedConnection)
        self._draft_chips, self._phone_ready = [], False  # the last good ViewModel's, as QML maps / identity True
        self._dict_ok = True  # DICTAVAIL1: the last good ViewModel's dictation_available; only identity False is off
        self._attach_ok = False  # attachAvailable; _update_attach owns it
        self._start_ok = False  # startAvailable; _update_attach owns it
        self._can_start = False  # the service's can_start, read once per setConnection, never on a watch tick
        self._file_attacher, self._file_ok, self._file_busy = None, False, False  # FILEATT1: fileAttachAvailable
        self._picture = None        # BLOCKPNG1: the one picture job, a dict; None when there is none
        self._pictureMade.connect(self._picture_made, Qt.ConnectionType.QueuedConnection)
        self._output_ready, self._output_notice = False, {}  # CHATFILEUI1: off until the shell can open and save
        self._pictures, self._pictures_asked = {}, set()  # CHATFILEWIRE1: "row id#place" -> answer; asked, no answer yet
        self._asideDone.connect(self._aside_answer, Qt.ConnectionType.QueuedConnection)
        self._speech_ok = self._speaking = False  # FACESPEAKBIND1A2: speechAvailable / speaking
        self._speak_job, self._speak_fed = None, 0
        self._await_turn, self._answer_id, self._await_anchor = None, "", None  # FACECILA4D K74: the turn this device last sent, its reply row
        self._sent = None  # NITROONCE1: (text, id) of the draft that was sent and is not answered yet
        self._lost = None  # NITROONCE1: (sent text, whole draft, row ids shown then) of a send without an answer
        self._older_sent, self._auto_stale = False, None  # F6: _page_click; F4: _auto
        self._first = first  # FIRSTANSWIRE1: the shell's recorder of first text / first sound; None measures nothing
        self._first_key = self._first_at = None  # the talk key press; the press behind the send that runs now
        self._first_wait = []  # accepted turns whose reply text is not shown yet
        self._first_next, self._first_job = None, None  # the turn whose speech job comes next; (job, turn) once it came
        self._speak_due = self._speak_since = 0  # speak_requests whose job may still be unseen; accepted ones since the last turn
        self._first_off = False  # FIRSTANSWIRE1FIX3: a speak_request's answer was lost: no first sound for the rest of this window's life
        factory, post = speech_out if type(speech_out) is tuple and len(speech_out) == 2 else (None, None)
        self._player = speak_player.Player(speak_out_qt.QtOutput(
            self._fetch, lambda job, index: self._play("chunk_done", job, index),
            lambda job, index, refused: self._play("stop"), factory=factory, post=post,
            on_active=self._first_sound))  # no retry
        self._down_since, self._off_shown = None, False  # LOCALOFF1: the service-off screen
        self._pair_switch = self._pair_opened = self._door_reader = self._shooter_maker = None  # SETTINGS1: the shell's
        self._door, self._pair_stuck = None, False
        self._settings_open = self._no_shots = self._restart_note = False
        self._starter, self._switch = None, None
        self._service_starting, self._service_note = False, ""
        self._serviceDone.connect(self._service_answer, Qt.ConnectionType.QueuedConnection)
        self._probe_timer = QTimer(self)  # re-probes a down loopback link
        self._probe_timer.setInterval(SERVICE_PROBE_MS)
        self._probe_timer.timeout.connect(self._probe_tick)
        self.refresh()

    # --- service -> view ---------------------------------------------------------------------------------

    def _clock(self, source=None):
        try:
            t = (source or self._now)()
            return float(t) if type(t) in (int, float) and math.isfinite(t) else None
        except Exception:
            return None

    def _convert(self, row):
        hit = self._cache.get(row.entry_id) if type(row) is port.Row and type(row.entry_id) is str else None
        if hit is not None and hit[0] == row:
            self._cache[row.entry_id] = (row, hit[1])  # keep the current record: Row == equates 1 and True, notices read it
            return hit[1]
        out = row_dict(row)
        if out is not None:
            self._cache[row.entry_id] = (row, out)
        return out

    @Slot()
    def refresh(self):
        """Pull one ViewModel, then advance dictation on it."""
        out = self._pull()
        self._dict_tick()
        return out

    def _read(self):
        """One service view read; a raise comes back as the exception."""
        try:  # ATTINTAKE1R: the local window pulls its own device's view (its draft chips); old fakes take none
            local = type(self._mode) is str and self._mode == "local" and self._view_takes_device
            return self._service.view(port.LOCAL_DEVICE) if local else self._service.view()
        except Exception as exc:
            return exc

    def _watch(self):
        """FACEREFRESH1: pull once when the service view differs from the last pulled read; sample/unpaired never."""
        self._show_shot_question(self._shot_asks and self._shot_waits())  # DORASHOT2: gone when nobody answered
        if not (type(self._mode) is str and self._mode in ("remote", "local")):
            return
        try:
            changed = _marker(self._read()) != self._seen
        except Exception:
            changed = True
        if changed:
            self._pull()  # not refresh(): dictation keeps its own 100 ms cadence

    def _pull(self):
        """Pull one ViewModel; a raise, a late answer or a wrong type marks the link unreachable, rows kept."""
        t0 = self._clock()
        vm = self._read()
        t1 = self._clock()
        late = t0 is None or t1 is None or t1 - t0 > TIMEOUT_SECONDS
        self._seen = _UNSEEN if late else _marker(vm)  # a late read is retried on the next watch tick
        flipped = False
        try:
            if late or type(vm) is not port.ViewModel or type(vm.rows) not in (tuple, list):
                self._note(vm)
                return self._set_link("unreachable")
            seen, records = set(), []
            for r in vm.rows:  # a repeated str id keeps its first record only
                key = r.entry_id if type(r) is port.Row and type(r.entry_id) is str else None
                if key is None or key not in seen:
                    seen.add(key)
                    records.append(r)
            new = fold(records, self._convert)
            cache = {d["entryId"]: self._cache[d["entryId"]] for d in new if d["entryId"] in self._cache}
            texts = {k: v[0].text for k, v in cache.items()}
            self._cache, self._texts = cache, texts  # before apply: a row-signal handler's copyText sees the new rows
            self._stills = {k: s for k, s in self._stills.items() if self._shown_block(*k) == s["block"]}
            self._still_jobs = {k: j for k, j in self._still_jobs.items() if self._shown_block(*k) == j["block"]}
            self._live = {k: b for k, b in self._live.items() if self._shown_block(*k) == b}
            self._rows.apply(new)
            self._first_text(cache)
            # the cache holds exactly the shown rows: the folded "earlier" row and hidden records get no notice;
            # retry_available False: port.COMMANDS has no retry command (K8)
            notices = {eid: n for eid, (r, _) in cache.items()  # the dictation's and the link's keys, never a row's
                       if eid not in ("dict", "link") and (n := notice_view.for_row({"entry_id": eid, "failed": r.failed}, False)) is not None}
            if notices != self._notices:
                self._notices = notices
                self.noticesChanged.emit()
            self._vm = vm
            flags = {k: getattr(vm, k, False) is True for k in self._flags}  # identity: 1 or a bool subclass is off
            flipped, self._flags = flags != self._flags, flags
            drafts = getattr(vm, "draft_chips", ())
            drafts = [d for d in (chip_dict(c) for c in drafts if type(c) is port.Chip) if d["attachmentId"]] \
                if type(drafts) in (tuple, list) else []
            if drafts != self._draft_chips:
                self._draft_chips = drafts
                self.draftChipsChanged.emit()
            ready = getattr(vm, "phone_ready", False) is True
            if ready != self._phone_ready:
                self._phone_ready = ready
                self.phoneReadyChanged.emit()
            dict_ok = getattr(vm, "dictation_available", True) is not False  # DICTAVAIL1: absent (old service) = on
            if dict_ok != self._dict_ok:
                self._dict_ok = dict_ok
                if not dict_ok and self._dict is not None:
                    self._dict.cancel()  # the engine went away mid-listen: drop the take, nothing is uploaded
                self.dictChanged.emit()
            folded = getattr(vm, "folded", 0)  # FACECILA4C
            folded = folded if type(folded) is int and 0 <= folded <= 2**31 - 1 else 0  # F5: a Qt int holds it
            if folded != self._folded:
                self._folded = folded
                self.foldedChanged.emit()
            newer = getattr(vm, "newer", 0)  # FACECILA4D K72: rows below this device's page; > 0 means paged
            newer = min(newer, 2**31 - 1) if type(newer) is int and newer > 0 else 0  # a Qt int holds it
            if newer > 0:
                self._older_sent = False  # F6: the page shows; showNewest is allowed by newer itself
            if newer != self._newer:
                self._newer = newer
                self.newerChanged.emit()
            if type(vm.mode) is str and vm.mode in composer.MODES and vm.mode != self._c.mode:
                self._commit(composer.step(self._c, composer.event("mode_set", vm.mode))[0])
            self._reason = self._older = ""  # a readable view: the last failure is over
            self._set_link(vm.link if type(vm.link) is str and vm.link in port.LINK_STATES else "unknown")
            self._arrived(vm)
            self._speech(vm)
            self._brain_follow(records)
        except Exception:
            self._set_link("unreachable")
        if flipped:  # after link and panes, and past a raise: self._flags is already committed
            self.flagsChanged.emit()

    def _set_link(self, link):
        want, changed = "ok" if link == "ok" else "unreachable", link != self._link
        self._link = link  # link, then composer, then linkChanged: no handler sees unreachable with Send on
        if want != self._c.link:
            self._commit(composer.step(self._c, composer.event("link_changed", want))[0])
        if changed:
            self.linkChanged.emit()
        if changed and link == "ok" and (self._brain_raw is None or not self._export_available()):
            self._read_brain(True)  # BRAINPICK4: the service came up after the window; one read per link, no timer
        self._update_status()
        self._update_panes()
        self._update_attach()
        self._probe_arm()  # LOCALOFF1: a down loopback link starts the probe clock

    def _update_attach(self):
        """attachAvailable: a shooter, a local or remote service on link "ok" (port refuses any other link), a good
        ViewModel and fewer than DRAFT_CAP draft chips. QML reads only this flag; the cap never reaches QML."""
        ok = (self._shooter is not None and type(self._mode) is str and self._mode in ("local", "remote")
              and self._link == "ok" and type(self._vm) is port.ViewModel and len(self._draft_chips) < DRAFT_CAP)
        if ok != self._attach_ok:
            self._attach_ok = ok
            self.attachAvailableChanged.emit()
        # FILEATT1: the same link / ViewModel / cap rule, a shell reader, an uploading service, and local or loopback
        file_ok = (callable(self._file_attacher) and type(self._mode) is str and self._mode in ("local", "remote")
                   and self._link == "ok" and type(self._vm) is port.ViewModel and len(self._draft_chips) < DRAFT_CAP
                   and self._export_local() is True and callable(getattr(self._service, "upload", None))
                   and callable(getattr(self._service, "send", None)))
        if file_ok != self._file_ok:
            self._file_ok = file_ok
            self.fileAttachAvailableChanged.emit()
        # AC2VIEW1: Başlat only when the service itself says it can start (K41): in local mode the service object says it;
        # OWNWIN1: over a link only the view that the service made for this window, never the client object
        start_ok = (type(self._mode) is str and self._link == "ok" and type(self._vm) is port.ViewModel and (
            self._can_start if self._mode == "local" else self._mode == "remote" and self._vm.can_start is True))
        if start_ok != self._start_ok:
            self._start_ok = start_ok
            self.startAvailableChanged.emit()

    def _update_panes(self):
        """board/remaining/topics from the last good ViewModel and this object's clock; never calls the service.

        A missing clock keeps the old values; a signal fires only when its dict changes."""
        try:
            now = self._clock()
            if now is None:
                return
            vm = self._vm if type(self._vm) is port.ViewModel else None
            wall = self._clock(self._wall) if self._wall else None
            for attr, signal, value in (
                    ("_board", self.boardChanged, board_view.to_face(getattr(vm, "board", None), now)),
                    ("_remaining", self.remainingChanged, remaining.to_view(getattr(vm, "remaining", None), now,
                                      ids=getattr(vm, "remaining_ids", None))),
                    ("_topics", self.topicsChanged, topics_view.to_face(getattr(vm, "topics", None), now)),
                    ("_jobs", self.jobsChanged, dict(getattr(vm, "jobs", None) or {})),
                    ("_job_detail", self.jobDetailChanged, _detail_map(vm)),
                    ("_warm", self.warmChanged, _warm_map(vm, self._link)),
                    ("_alert", self.alertChanged, _alert_map(vm, self._link == "ok" and self._may_say_seen(vm))),
                    ("_holo", self.holoViewChanged, self._holo_once(vm)),
                    ("_brain", self.brainChanged, self._brain_shown()),
                    ("_proposals", self.proposalsChanged, remaining.proposals_view(getattr(vm, "proposals", None))),
                    ("_conveyor", self.conveyorChanged,
                     board_view.controls(getattr(vm, "board", None), now if wall is None else wall,
                                         getattr(vm, "conveyor_requests", ())))):
                if value != getattr(self, attr):
                    setattr(self, attr, value)
                    signal.emit()
            cards = self._card_map(vm, now)
            if cards != self._cards:
                self._cards = cards
                self.cardsChanged.emit()
        except Exception:
            pass  # labels stay as they were; nothing crosses into Qt

    def _holo_once(self, vm):
        """E2WIRE1: _holo_map of this card, made again only when the card or the right to close it changed."""
        key = (self._link == "ok" and self._own_window(), getattr(vm, "holo", None))
        if key != self._holo_seen[0]:
            self._holo_seen = (key, _holo_map(vm, key[0]))
        return self._holo_seen[1]

    def _own_window(self):
        """This PC's own window: local mode, or a link to exactly this PC's own service (AC2WIRE2); that service decides."""
        return type(self._mode) is str and (self._mode == "local" or (
            self._mode == "remote" and type(self._address) is str and self._address == LOCAL_ADDRESS))

    def _may_say_seen(self, vm):
        """E3SEEN3: "Gördüm" only, no other command: this PC's own window, or a paired second PC's whose service knows it.

        Sign of such a service: its view names the sent ids (a tuple), which came after the second PC's "Gördüm"."""
        return self._own_window() or (type(self._mode) is str and self._mode == "remote"
                                      and type(getattr(vm, "sent_ids", None)) is tuple)

    def _card_map(self, vm, now):
        """cardId -> card_view.to_face for the newest CARD_CAP approval cards, in the view model's order."""
        local = self._own_window()
        rows = getattr(vm, "rows", ())
        newest = {}
        for r in reversed(rows if type(rows) in (tuple, list) else ()):
            if len(newest) >= CARD_CAP:
                break
            if type(r) is not port.Row or r.kind != "approval_card":
                continue
            rec = card_view.to_face(r, local, now)
            if type(rec) is dict and rec.get("cardId") not in newest:
                newest[rec["cardId"]] = rec
        return dict(reversed(newest.items()))

    @Slot(str, str)
    def cardTap(self, card_id, choice):
        """Local window only, a known decidable card, approve/reject: port card_tap via validate and the service."""
        try:
            if not self._own_window():  # read at tap time, not from face.cards
                return self._refuse("not_local")
            if type(choice) is not str or choice not in port.CHOICES:
                return self._refuse("bad_choice")
            rec = self._cards.get(card_id) if type(card_id) is str else None
            if rec is None:
                return self._refuse("unknown_card")
            if rec.get("canDecide") is not True:
                return self._refuse("card_locked")
            if card_id in self._inflight:
                return self._refuse("card_busy")
            if self._link != "ok":
                return self._refuse("link_unreachable")
            d = {"name": "card_tap", "card_id": card_id, "choice": choice}
            checked = port.validate(d, self._vm)
            if type(checked) is port.Refusal:
                return self._refuse(checked.reason)
            self._inflight.add(card_id)
            try:
                return self._send(d)
            finally:
                self._inflight.discard(card_id)
        except Exception:
            return self._refuse("internal")

    @Slot(str)
    def alertSeen(self, alert_id):
        """E3VIEW1 "Gördüm": where _may_say_seen holds, and only the alert it shows (validate compares the id).
        The strip stays until the service's view has no alert. An alert never speaks (Salih, 23 Dec 12:40)."""
        try:
            if not self._may_say_seen(self._vm):  # read at tap time
                return self._refuse("not_local")
            if type(alert_id) is not str:
                return self._refuse("unknown_alert")
            return self._submit(("alert", alert_id), {"name": "alert_seen", "alert_id": alert_id}, "alert_busy")
        except Exception:
            return self._refuse("internal")

    @Slot(str)
    def cardBasis(self, card_id):
        """basisAvailable is False (K7): counted only."""
        self.card_basis_calls += 1

    @Slot("QVariant")
    def noticeAction(self, action_id):
        """The dictation notice goes to DictBind first; otherwise never submits, counted only (like cardBasis).

        NITROONCE1: "retry:link" of a refused window asks the Predator once more, one ask per press."""
        try:
            if type(action_id) is str and action_id == LINK_RETRY and self._can_ask_again():
                self._service.ask_again()
                self._seen = _UNSEEN  # the next watch tick pulls, which starts a poll that has stopped
                return
            name, _, notice_id = str(action_id).partition(":") if type(action_id) is str else ("", "", "")
            if self._dict is not None and self._dict.action(notice_id, name) is True:
                self._dict_tick()
                return
        except Exception:  # nosec B110 - falls through to the existing route
            pass
        if type(action_id) is str and action_id == "close:restart":  # SETTINGS1FIX2: he has read the restart sentence
            self._restart_note = False
            self.noticesChanged.emit()
            return
        self.notice_action_calls += 1

    @Slot(str)
    def paneTab(self, tab):
        """Window-local tab switch; nothing goes to the service, an unknown value is ignored."""
        try:
            if type(tab) is str and tab in PANE_TABS and tab != self._pane["tab"]:
                self._pane = {"tab": tab}
                self.paneChanged.emit()
        except Exception:
            pass

    @Slot(str)
    def topicOpen(self, topic_id):
        """A topic shown in face.topics: port topic_open, one in flight per id; flag off: counted only."""
        try:
            if self._flags["topic_switch"] is not True:
                self.unavailable["topicOpen"] += 1
                return None
            items = self._topics.get("items")
            known = type(topic_id) is str and type(items) is list and any(
                type(i) is dict and i.get("topicId") == topic_id for i in items)
            if not known:
                return self._refuse("unknown_topic")
            return self._submit(("topic", topic_id), {"name": "topic_open", "topic_id": topic_id}, "topic_busy")
        except Exception:
            return self._refuse("internal")

    @Slot(str)
    def stopJob(self, job_id):
        """FACEJOBS1: Durdur on a running or waiting (AC2VIEW1), stoppable job in face.jobs: port stop_job, one in flight per id."""
        try:
            running = (self._jobs.get("running") or []) + (self._jobs.get("queued") or [])
            done = self._jobs.get("done") or []
            if type(job_id) is not str:
                return self._refuse("unknown_job")
            if any(i.get("id") == job_id for i in done):
                return None  # a finished job: no-op, nothing sent
            item = next((i for i in running if i.get("id") == job_id), None)
            if item is None:
                return self._refuse("unknown_job")
            if item.get("stoppable") is not True:
                return self._refuse("not_stoppable")
            if item.get("state") not in ("sürüyor", "durdurulamadı", "sırada"):
                return None  # already stopping or stopped: nothing sent
            return self._submit(("job", job_id), {"name": "stop_job", "job_id": job_id}, "job_busy")
        except Exception:
            return self._refuse("internal")

    @Slot(str)
    def goJob(self, job_id):
        """VXMARK1: Başlat under the question of an approved small plan: port work_go, only for a row that asks it."""
        try:
            if type(job_id) is not str:
                return self._remaining_result(self._refuse("unknown_job"))
            item = next((i for i in self._jobs.get("queued") or [] if i.get("id") == job_id), None)
            if item is None:
                return self._remaining_result(self._refuse("unknown_job"))
            if not self._start_ok or type(item.get("go")) is not str or not item["go"]:
                return self._remaining_result(self._refuse("not_offered"))
            return self._remaining_result(self._submit(
                ("job", job_id), {"name": "work_go", "job_id": job_id}, "remaining_busy"))
        except Exception:
            return self._refuse("internal")

    _REMAINING_NOTICES = {  # REMAININGADD1Q: a Kalanlar edit refusal in Turkish; the raw code is never shown
        "list_full": "Kalanlar listesi dolu",
        "unknown_proposal": "Bu öneri artık yok",
        "not_deferred": "Bu öneri ertelenmiş değil",
        "list_corrupt": "Kalanlar dosyası okunamadı",
        "unknown_item": "Bu satır artık yok",
        "ambiguous_item": "Bu satır listede birden çok kez var",
        "remaining_busy": "Önceki işlem sürüyor",
        "unknown_job": "Bu iş artık bekleyenlerde yok",
        "not_offered": "Bu iş şimdi başlatılamaz",
        "going": "Bu iş zaten başlatılıyor",
        "running": "Bu iş zaten çalışıyor",
        "waiting": "Bu iş “Gerçekten çalıştır” ile başlar",
        "expired": "Onayın süresi doldu; işi yeniden ekle",
    }

    @Slot(str)
    def addRemaining(self, proposal_id):
        """REMAININGADD1Q: Kalanlara ekle on an Öneriler line: port remaining_add, one edit in flight, not optimistic."""
        try:
            if type(proposal_id) is not str:
                return self._remaining_result(self._refuse("unknown_proposal"))
            return self._remaining_result(self._submit(
                ("remaining",), {"name": "remaining_add", "proposal_id": proposal_id}, "remaining_busy"))
        except Exception:
            return self._refuse("internal")

    @Slot(str)
    def removeRemaining(self, item_id):
        """REMAININGADD1Q: Çıkar on a Kalanlar row: port remaining_remove with the host's item id, not optimistic."""
        try:
            if type(item_id) is not str:
                return self._remaining_result(self._refuse("unknown_item"))
            return self._remaining_result(self._submit(
                ("remaining",), {"name": "remaining_remove", "item_id": item_id}, "remaining_busy"))
        except Exception:
            return self._refuse("internal")

    @Slot(str)
    def startRemaining(self, item_id):
        """AC2VIEW1: Başlat on a Kalanlar row: port remaining_start with the host's item id, not optimistic."""
        try:
            if type(item_id) is not str:
                return self._remaining_result(self._refuse("unknown_item"))
            return self._remaining_result(self._submit(
                ("remaining",), {"name": "remaining_start", "item_id": item_id}, "remaining_busy"))
        except Exception:
            return self._refuse("internal")

    def _remaining_result(self, result):
        """The notice under the strip: a Turkish line per refusal; a link failure keeps the unavailable notice."""
        reason = getattr(result, "reason", None)
        notice = "" if result is None or reason in ("service", "link_unreachable") else (
            self._REMAINING_NOTICES.get(reason, "İşlem yapılamadı"))
        if notice != self._remaining_notice:
            self._remaining_notice = notice
            self.remainingNoticeChanged.emit()
        return result

    _BRAIN_NOTICES = {  # BRAINPICK3B: a refused choice in Turkish; the raw code is never shown
        "not_available": "Model seçimi burada kullanılamıyor",
        "unknown_model": "Bu model sunulmuyor",
        "bad_effort": "Bu model bu düzeyi desteklemiyor",
        "save_failed": "Seçim kaydedilemedi",
        "brain_busy": "Önceki seçim sürüyor",
    }

    def _read_brain(self, ahead=False):
        """The saved choice and its menu from the service's optional brain_pick().

        ahead: no person asked, so a service that read it with its own poll (brain_ahead) opens no connection for it.

        BRAINPICK4: a read that fails or gives no usable record keeps the last good one. It runs off the window
        thread, one at a time; a read asked meanwhile runs once after it, so a save is never answered by an older one."""
        try:
            read = getattr(self._service, "brain_ahead", None) if ahead else None
            read = self._service.brain_pick if read is None else read
        except Exception:  # no such source
            return
        if not self._brain_asks():
            return
        if self._brain_job is not None:
            self._brain_again = "ahead" if ahead and self._brain_again != "asked" else "asked"
            return
        job = self._brain_job = object()

        def done(got):
            if job is not self._brain_job:  # another connection since
                return
            self._brain_job = None
            if not self._brain_again and _brain_map(got, True):  # a choice sent since makes this answer the older one
                self._brain_raw = got
            again, self._brain_again = self._brain_again, False
            if again:
                self._read_brain(again == "ahead")
            self._update_panes()
        self.runAside(read, done)

    def _brain_asks(self):
        """This PC's window and the second PC's; never a sample or an unpaired window."""
        return type(self._mode) is str and (self._mode == "local"
                                            or self._mode == "remote" and type(self._address) is str)

    def _brain_shown(self):
        """The chip's map with its menu, the same in this PC's window and the second PC's (HOSTPACK2)."""
        return _brain_map(self._brain_raw, self._link == "ok" and self._brain_asks())

    def _brain_follow(self, records):
        """The second PC's chip reads again on a new row too: the choice may have changed at the other window."""
        row = getattr(records[-1], "entry_id", None) if records else ""
        row = row if type(row) is str else ""
        last, self._brain_row = self._brain_row, row
        if last is not None and row != last and not self._export_available():
            self._read_brain(True)

    @Slot()
    def openBrain(self):
        """BRAINPICK3B: the chip's menu opens: read the choice again and drop the old notice."""
        self._brain_result(None)
        self._read_brain()
        self._update_panes()

    @Slot(str, str)
    def chooseBrain(self, family, effort):
        """BRAINPICK3B: one menu entry: port brain_choice, not optimistic; the chip shows only what was saved."""
        try:
            offered = {row["family"]: row["efforts"] for row in self._brain.get("menu", ())}
            if type(family) is not str or family not in offered:
                return self._brain_result(self._refuse("unknown_model"))
            if type(effort) is not str or effort not in offered[family]:
                return self._brain_result(self._refuse("bad_effort"))
            result = self._brain_result(self._submit(
                ("brain",), {"name": "brain_choice", "family": family, "effort": effort}, "brain_busy"))
            self._read_brain()  # after a refusal too: a lost answer may have been saved
            self._update_panes()
            return result
        except Exception:
            return self._refuse("internal")

    def _brain_result(self, result):
        """The notice in the menu: a Turkish line per refusal, "" once a choice was accepted."""
        reason = getattr(result, "reason", None)
        notice = "" if result is None else self._BRAIN_NOTICES.get(reason, "İşlem yapılamadı")
        if notice != self._brain_notice:
            self._brain_notice = notice
            self.brainNoticeChanged.emit()
        return result

    @Slot()
    def recap(self):
        """port recap ("Neredeydik?"), one in flight; flag off: counted only."""
        try:
            if self._flags["recap"] is not True:
                self.unavailable["recap"] += 1
                return None
            return self._submit(("recap",), {"name": "recap"}, "recap_busy")
        except Exception:
            return self._refuse("internal")

    # --- attachments: draft chips from the view, one queued screenshot, detach and phone through the gate ---

    @Slot()
    def attachScreenshot(self):
        """One shooter.take() queued on this (GUI) thread; busy: nothing; no shooter: "not_available"."""
        try:
            if self._shooter is None:
                return self._refuse("not_available")
            if self._shot_busy or self._shot_asks or getattr(self._shooter, "busy", False) is True:
                return None
            self._shot_busy, self._shot_closed = True, False
            self.shotBusyChanged.emit()
            self._shoot.emit()  # queued, never a thread: take() touches the QWindow
            return None
        except Exception:
            return self._refuse("internal")

    def _take(self):
        self._run_shot("take")

    def _send_shot(self):
        self._run_shot("send_waiting")

    def _run_shot(self, name):
        waits = False
        try:
            result = getattr(self._shooter, name)()
            waits = self._shot_waits()
            why = getattr(result, "reason", None)  # duck-typed refusal: this module never imports the shooter's
            if waits and self._shot_closed:  # the window was closed meanwhile: forget it as "Vazgeç" does
                waits = False
                self._shooter.drop_waiting()
            elif not waits and type(why) is str and why:
                self._refuse(why)
        except Exception:
            self._refuse("internal")
        finally:
            self._shot_busy = False
            self.shotBusyChanged.emit()
            self._show_shot_question(waits)

    # --- DORASHOT2: the one question before a screenshot with a Dora window on it; the window's title never comes here ---

    def _shot_waits(self):
        try:
            return getattr(self._shooter, "waiting", False) is True
        except Exception:
            return False

    def _show_shot_question(self, asks):
        if asks != self._shot_asks:
            self._shot_asks = asks
            self.shotQuestionChanged.emit()

    @Slot()
    def shotSend(self):
        """"Gönder": the kept picture goes out once, queued on this thread; no question: nothing."""
        if not self._shot_asks:
            return
        self._show_shot_question(False)
        self._shot_busy = True
        self.shotBusyChanged.emit()
        self._shotYes.emit()

    @Slot()
    def shotCancel(self):
        """"Vazgeç", or the shell closed the window: the kept picture is forgotten, one still being taken is not kept."""
        if not self._shot_asks:
            self._shot_closed = True  # read by a running take only; the next take starts without it
            return
        try:
            self._shooter.drop_waiting()
        except Exception:
            self._refuse("internal")
        self._show_shot_question(False)

    @Slot(str)
    def detach(self, attachment_id):
        """port detach, only for an id among face.draftChips; anything else sends nothing."""
        try:
            if type(attachment_id) is not str or attachment_id not in [d["attachmentId"] for d in self._draft_chips]:
                return None
            return self._submit(("detach", attachment_id), {"name": "detach", "attachment_id": attachment_id},
                                "detach_busy")
        except Exception:
            return self._refuse("internal")

    @Slot(str)
    def sendToPhone(self, attachment_id):
        """port attachment_to_phone, only when phoneReady and a shown row chip is pc-origin, phone "" or "failed"."""
        try:
            if not self._phone_ready or not port.is_attachment_id(attachment_id) or type(self._vm) is not port.ViewModel:
                return None
            if not any(type(c) is port.Chip and c.attachment_id == attachment_id and c.origin == "pc"
                       and c.phone in ("", "failed")
                       for r in self._vm.rows if type(r) is port.Row and type(r.chips) in (tuple, list)
                       for c in r.chips):
                return None
            return self._submit(("phone", attachment_id),
                                {"name": "attachment_to_phone", "attachment_id": attachment_id}, "phone_busy")
        except Exception:
            return self._refuse("internal")

    # --- pairing: pair_form drives face.pair, pair_show drives face.pairCode; no code in a log, Refusal or repr ---

    def _pair_step(self, event):
        form, effects = pair_form.step(self._form, event)
        if form != self._form:
            self._form = form
            self.pairChanged.emit()
        return effects

    @Slot(str, str)
    def pairEdit(self, field, text):
        try:
            self._pair_step(pair_form.Edit(field, text))
        except Exception:
            self._refuse("internal")

    @Slot()
    def pairReset(self):
        try:
            self._pair_step(pair_form.Reset())
        except Exception:
            self._refuse("internal")

    @Slot()
    def pairSubmit(self):
        """service.pair on a pool thread, one call in flight; a service without pair: counted only."""
        try:
            pair = getattr(self._service, "pair_over", None)  # a remote service: over the key its server refused
            if not callable(pair):
                pair = getattr(self._service, "pair", None)
            if not callable(pair):
                self.pair_unavailable += 1
                return None
            if self._pair_busy:  # checked before Submit: the form never says "sending" without a call behind it
                return self._refuse("pair_busy")
            for effect in self._pair_step(pair_form.Submit()):
                if type(effect) is pair_form.Pair:
                    self._pair_busy = True
                    self._pair_timer.start()
                    QThreadPool.globalInstance().start(lambda: self._pair_worker(pair, effect))
            return None
        except Exception:
            self._pair_busy = False
            self._pair_timer.stop()
            return self._refuse("internal")

    def _pair_worker(self, pair, effect):
        """Pool thread: the outcome word only crosses back; an exception's text is never kept."""
        try:
            answer = pair(effect.address, effect.port, effect.code, effect.name)
            if type(answer) is str:
                outcome = "ok"
            elif type(answer) is port.Refusal:
                reason = answer.reason
                locked = type(reason) is str and reason.startswith("locked:")  # the form reads the minutes
                outcome = reason if locked else PAIR_OUTCOMES.get(reason, "error")
            else:
                outcome = "error"
        except Exception:
            outcome = "error"
        try:
            self._pairDone.emit(outcome)
        except Exception:  # the view is gone
            pass

    def _pair_answer(self, outcome):
        self._pair_busy = False
        if self._pair_timer.isActive():  # inactive: timed out or reset, so this answer is late and ignored
            self._pair_timer.stop()
            self._pair_result(outcome)
        elif outcome == "ok":  # late, but the key is saved: the form keeps its word, the window opens the talk
            try:
                self._pair_enter()
            except Exception:  # nothing leaves the slot
                self._refuse("internal")

    def _pair_timeout(self):
        self._pair_timer.stop()
        self._pair_result("unreachable")

    def _pair_result(self, outcome):
        try:
            before = self._form.status
            self._pair_step(pair_form.Result(outcome))
            if before == "sending" and self._form.status == "done":
                self.paired.emit()
                self._pair_enter()
        except Exception:
            self._refuse("internal")

    def _pair_enter(self):
        """SETTINGS1: a window that was not paired goes on with the paired service, without a restart. A re-pair over a
        link that stands (pair_over) keeps its service. Without a service the pairing screen says to start again."""
        if self._mode != "unpaired" or self._pair_switch is None:
            return
        self._no_shots = self._restart_note = False  # an earlier pairing's words are not this one's
        try:
            got = self._pair_switch()
        except Exception:
            got = None
        self._pair_stuck = not (type(got) is tuple and len(got) == 2 and type(got[1]) is str and got[1] != "")
        if self._pair_stuck:
            self.settingsChanged.emit()
            return
        service, address = got
        if self._shooter_maker is not None:
            try:
                self._shooter = self._shooter_maker(service)
            except Exception:  # the pairing still counts; the open talk and the page say pictures need a restart
                self._shooter, self._no_shots, self._restart_note = None, True, True
        self.noticesChanged.emit()
        self._adopt(service, address)
        self._probe_arm()
        if self._pair_opened is not None:
            self._pair_opened(service)

    def setPairSwitch(self, switch, opened=None):
        """The shell's: switch() -> (service, address) of the pairing just saved, None without one (Qt thread);
        opened(service) wires what else the shell hangs on a service."""
        self._pair_switch, self._pair_opened = switch, opened

    def setShooterMaker(self, maker):
        """The shell's: maker(service) -> the screenshot taker for a service that uploads, else None."""
        self._shooter_maker = maker

    # --- the settings page (SETTINGS1) ---

    def setDoorReader(self, reader):
        """The shell's: reader() -> (address, port) other PCs reach this machine's service at, ("", 0) without a network
        door, None = not known. Called only when the page opens over the loopback link."""
        self._door_reader = reader

    @Slot(bool)
    def settingsShown(self, shown):
        """The window's: the page opened or closed. A closed page acts on nothing and keeps no code."""
        self._settings_open = shown is True
        if self._settings_open:
            self.settingsRead()
        else:
            self.pairCodeHide()

    @Slot()
    def settingsRead(self):
        """The page opened: read the door again, so a changed service config is never shown from before."""
        if not self._settings_open:
            return
        door = None
        if self._own_window():
            if self._mode == "local":
                door = ("", 0)  # the service inside this window listens on no network
            elif self._door_reader is not None:
                try:
                    door = self._door_reader()
                except Exception:
                    door = None
        if not (type(door) is tuple and len(door) == 2 and type(door[0]) is str and type(door[1]) is int):
            door = None
        self._door = door
        self.settingsChanged.emit()

    @Property("QVariantMap", notify=settingsChanged)
    def settings(self):
        """where: here (this PC runs the service) | remote | off | none; door: open | none | unknown."""
        mode = self._mode if type(self._mode) is str else ""
        own = self._own_window()
        address, number = self._door or ("", 0)
        return {"unpaired": mode == "unpaired", "stuck": self._pair_stuck, "canShowCode": own, "noShots": self._no_shots,
                "where": "here" if own else {"remote": "remote", "service_off": "off"}.get(mode, "none"),
                "door": "unknown" if self._door is None else "open" if address else "none", "address": address,
                "port": "" if not address or str(number) == pair_form.start().port else str(number)}

    @Slot()
    def pairCodeRequest(self):
        """This machine's service only: port pair_code, then pair_show's card; any other connection submits nothing."""
        try:
            if not self._settings_open or not self._own_window():  # a closed page asks for nothing
                return None
            self.pairCodeHide()  # the service keeps one code: a re-request voids the shown one, whatever comes back
            if not self._settings_open:  # the page closed while the old code went
                return None
            try:
                answer = self._service.send({"name": "pair_code"})
            except Exception as exc:  # ServiceUnavailable or any raise: a link failure, like _send
                self._note(exc)
                self._set_link("unreachable")
                return self._refuse("service")
            if type(answer) is port.Refusal:
                return self._refused(answer)
            shown = pair_show.show(answer.get("code"), answer.get("expires_in"), self._clock()) \
                if type(answer) is dict else None
            if shown is None:
                return self._refuse("malformed")
            self._shown = shown
            self._code_timer.start()
            self.pairCodeChanged.emit()
            return None
        except Exception:
            return self._refuse("internal")

    @Slot()
    def pairCodeHide(self):
        self._code_timer.stop()
        if self._shown is not None:
            self._shown = None
            self.pairCodeChanged.emit()

    def _tick_code(self):
        if pair_show.expired(self._shown, self._clock()):
            self.pairCodeHide()
        else:
            self.pairCodeChanged.emit()

    @Slot(str, str, int)
    def conveyorControl(self, action, slice_id, n):
        """FACECONVCTL1: one conveyor control click from the Konveyor tab; the strip
        reads "istendi" until a receipt answers. No card, no confirmation."""
        try:
            if action not in port.CONTROL_ACTIONS:
                return self._refuse("unsupported_action")
            if action in ("hold_slice", "release_slice", "prio_up", "prio_down"):
                rows = self._board.get("queue") or ()
                ids = {row.get("id") for row in rows if isinstance(row, dict)}
                if not slice_id or slice_id not in ids:
                    return self._refuse("unknown_slice")
            else:
                slice_id = ""
            d = {"name": "conveyor_control", "action": action, "slice": slice_id,
                 "n": n if action == "set_lanes" else 0}
            return self._submit(("conveyor", action, slice_id), d, "conveyor_busy")
        except Exception:
            return self._refuse("internal")

    @Slot()
    def holoClose(self):
        """E2WIRE1 "Kapat" and Escape on the card: this PC's own window only. The card goes when the service's view has none."""
        try:
            if not self._own_window():
                return self._refuse("not_local")
            return self._submit(("holo", "close"), {"name": "view_close"}, "view_busy")
        except Exception:
            return self._refuse("internal")

    def _submit(self, key, d, busy):
        """cardTap's tail: one in flight per key, link ok, validate, then _send."""
        if key in self._inflight:
            return self._refuse(busy)
        if self._link != "ok":
            return self._refuse("link_unreachable")
        checked = port.validate(d, self._vm)
        if type(checked) is port.Refusal:
            return self._refuse(checked.reason)
        self._inflight.add(key)
        try:
            return self._send(d)
        finally:
            self._inflight.discard(key)

    def _note(self, failure):
        """NITROWORD1: keep why the service failed; face.status and face.notices["link"] read it."""
        self._reason, self._older = _wire_reason(failure), _older(failure)

    def _refused(self, refusal):
        """A command's refusal; "unpaired" by the Predator takes the link down at once, as the same view answer does."""
        self._note(refusal)
        if self._reason == "unpaired" and self._mode == "remote":
            self._set_link("unreachable")
            self._seen = _UNSEEN  # the refusal may end before the next watch tick: it then pulls the same view again
        else:
            self._update_status()
        return self._refuse(refusal.reason if type(refusal.reason) is str else "error")

    def _hint(self, lost):
        if self._reason == "wire_version":
            return _SAME_PC_HINT if self._address == LOCAL_ADDRESS else _VERSION_HINTS[self._older]
        return _UNPAIRED_HINT if lost else ""

    def _update_status(self):
        """face.status from status_word's table; statusChanged only when word or tone changes, noticesChanged with the sentence."""
        ring = self._vm.ring if type(self._vm) is port.ViewModel else ""
        dring = self._dict.ring() if self._dict is not None else None
        if type(dring) is tuple and dring:
            ring = dring[0]  # dictation owns the ring while it is not None
        waiting = 0 if type(dring) is tuple and dring else getattr(self._vm, "waiting", 0)  # TURNQUEUE1R: dictation's ring is not the queue
        lost = self._reason == "unpaired" and type(self._mode) is str and self._mode == "remote"
        status = status_word.word("unpaired" if lost else self._mode, self._link, ring, self._address, self._reason, waiting)
        hint = self._hint(lost)
        mood = ring if type(ring) is str and ring else "idle"
        if mood != self._ring:
            self._ring = mood
            self.ringChanged.emit()
        moved, told = status != self._status, hint != self._status_hint
        self._status, self._status_hint = status, hint  # both are set before either signal
        if moved:
            self.statusChanged.emit()
        if told:
            self.noticesChanged.emit()

    def setConnection(self, mode, address):
        """The shell's connect Choice (mode, address); status_word reads any non-str as ""."""
        self._mode, self._address = mode, address
        self._can_start = getattr(self._service, "can_start", None) is True  # AC2VIEW1
        self._brain_raw = None  # BRAINPICK4: the last good record belongs to the service that gave it
        self._brain_job, self._brain_again, self._brain_row = None, False, None  # a late answer of the old one is dropped
        follow = getattr(self._service, "follow_brain", None)
        if callable(follow) and self._brain_asks():  # before the first view(): the poll starts with that
            follow(not self._export_available())  # as _brain_follow: this PC's window reads per link, not per row
        self._read_brain(True)
        self._seen = _UNSEEN  # the next watch tick pulls under the new mode
        self._speak_job, self._await_turn, self._await_anchor = None, None, None  # new link: no turn of the old link is awaited
        self._sent = self._lost = None  # an id belongs to the service it was sent to
        for turn in self._first_wait:
            self._mark("cancel", turn)
        self._first_wait, self._first_next, self._first_job = [], None, None
        self._speak_due = self._speak_since = 0
        self._older_sent, self._auto_stale = False, None
        self._set_answer("")
        self._play("stop")
        self._update_status()
        self._update_panes()
        self._update_attach()
        self.exportChanged.emit()
        self.settingsChanged.emit()
        self.settingsRead()  # another service: an open settings page reads its address again
        self._probe_arm()

    def _adopt(self, service, address):
        """The same window goes on with another service."""
        old, self._service = self._service, service
        close = getattr(old, "close", None) if old is not service else None
        if callable(close):  # a replaced RemoteService's long poll would run for the window's life
            try:
                close()
            except Exception:
                pass
        self.setConnection("remote", address)
        self.refresh()

    def _loopback_down(self):
        """LOCALOFF1: a remote link to this machine's own service that does not answer."""
        return (type(self._mode) is str and type(self._address) is str and self._mode == "remote"
                and self._address == LOCAL_ADDRESS and self._link == "unreachable" and not self._reason)

    def _service_off(self):
        if type(self._mode) is str and self._mode == "service_off":
            return True
        now = self._clock()
        return (self._loopback_down() and self._down_since is not None and now is not None
                and now - self._down_since >= SERVICE_PROBE_MS / 1000)

    def _probe_arm(self):
        """Re-probe a down loopback link every SERVICE_PROBE_MS; one full interval down reads as service off."""
        timer = getattr(self, "_probe_timer", None)
        if timer is None:  # __init__ before the probe timer exists
            return
        if self._loopback_down():
            if self._down_since is None:
                self._down_since = self._clock()
            if not timer.isActive():
                timer.start()
        else:
            timer.stop()
            self._down_since = None
        off = self._service_off()
        if off != self._off_shown:
            self._off_shown = off
            self.serviceChanged.emit()

    def _probe_tick(self):
        self.refresh()
        self._probe_arm()

    def setServiceStarter(self, start, switch):
        """The shell's Başlat pair: start() -> "" or the failure text (worker thread);
        switch() -> the loopback service or a failure text (Qt thread)."""
        self._starter, self._switch = start, switch

    @Slot()
    def startService(self):
        start = self._starter
        if self._service_starting or start is None or not self._off_shown:
            return  # a second press while starting is ignored
        self._service_starting, self._service_note = True, ""
        self.serviceChanged.emit()
        QThreadPool.globalInstance().start(lambda: self._service_worker(start))

    def _service_worker(self, start):
        try:
            note = start()
            note = note if type(note) is str else SERVICE_FAIL
        except Exception:
            note = SERVICE_FAIL
        try:
            self._serviceDone.emit(note)
        except Exception:  # the view is already gone
            pass

    def _service_answer(self, note):
        self._service_starting = False
        if not note:
            try:
                service = self._switch() if self._switch is not None else None
            except Exception:
                service = None
            if service is None or type(service) is str:
                note = service or SERVICE_FAIL
            else:  # the same window, now on the started service over loopback
                self._adopt(service, LOCAL_ADDRESS)
        self._service_note = note
        self._probe_arm()
        self.serviceChanged.emit()

    @Property(bool, notify=serviceChanged)
    def serviceOff(self):
        return self._off_shown

    @Property(str, notify=serviceChanged)
    def serviceNote(self):
        return self._service_note

    @Property(bool, notify=serviceChanged)
    def serviceStarting(self):
        return self._service_starting

    def _dict_step(self):
        step = self._d3.state
        return step if type(step) is str and step in ("recording", "transcribing", "review", "edit") else "idle"

    def _notify_composer(self, changed=False):
        # A text commit or flow update can already have published this step.
        step = self._dict_step()
        if changed or step != self._shown_step:
            self._shown_step = step
            self.composerChanged.emit()

    def _commit(self, c):
        # NITROONCE1: an emptied draft is over, and (NITROONCE1FIX F5) so is one whose words changed: the same words
        # again are a new draft with a new id
        if getattr(c, "text", None) in ("", None) or c.text != getattr(self._c, "text", None):
            self._sent = self._lost = None
        if c != self._c:
            self._c = c
            self._notify_composer(changed=True)
            if getattr(c, "state", None) == composer.LISTENING:
                self._play("mic_on")  # FACESPEAKBIND1A2: the mic stops reading aloud

    def _refuse(self, reason):
        self.last_refusal = port.Refusal(reason)
        self.lastRefusalChanged.emit()
        return self.last_refusal

    # --- view -> service ---------------------------------------------------------------------------------

    def _send(self, d):
        """One validated command to the service; None when it was accepted, else the Refusal recorded."""
        t0 = self._clock()
        try:
            answer = self._service.send(d)
        except Exception as exc:
            answer = exc  # not a Command: handled as not answering below
        t1 = self._clock()
        if type(d) is dict and d.get("name") == "speak_request" and type(answer) is not port.Refusal:
            if type(answer) is port.Command:  # a late answer counts too: the service has started the job
                self._speak_due += 1
                self._speak_since += 1
            elif not self._first_off:  # lost: its job may show at any later time and cannot be told from a turn's own
                self._first_off = True
                self._mark("lost")
        late = t0 is None or t1 is None or t1 - t0 > TIMEOUT_SECONDS  # or unclocked, like refresh: not answering
        if not late and type(answer) is port.Refusal and type(answer.reason) is str and answer.reason.strip():
            return self._refused(answer)
        if late or type(answer) is not port.Command:  # a raise, a wrong type or a blank refusal: not answering
            if type(d) is dict and d.get("name") == "send_text":
                newer = getattr(self._vm, "newer", None)  # a paged view does not show the newest rows
                paged = type(newer) is not int or newer != 0
                sent_id = d.get("send_id")  # NITROONCE1FIX: only the service's receipt of this id tells the arrival
                self._lost = None if paged or not sent_id else (sent_id, self._c.text)
            self._note(answer)
            self._set_link("unreachable")
            return self._refuse("service")
        if type(d) is dict and d.get("name") in PAGE_COMMANDS:
            self._lost = None  # other rows are shown now: none of them tells that the lost message arrived
        if type(d) is dict and d.get("name") == "send_text":  # FACECILA4D K74: await this turn's reply row only
            self._sent = self._lost = None  # answered; a split draft's rest gets its own id
            turn = answer.entry_id if type(answer) is port.Command else None
            self._await_turn = turn if type(turn) is str and turn.startswith("in:pc:") and len(turn) > 6 else None
            self._speak_since = 0
            # K77: the newest row before this turn (no note row, a reply replaces it); the turn's rows follow it
            newer = getattr(self._vm, "newer", None)
            seen = self._vm_ids(self._vm) if type(newer) is int and newer == 0 else []
            self._await_anchor = next((i for i in reversed(seen) if not i.startswith("note:")), None)
            self._set_answer("")
            if self._await_turn is not None and self._first_at is not None:
                self._mark("sent", self._await_turn, self._first_at)
                self._first_wait = [*self._first_wait, self._await_turn][-FIRST_WAIT:]
        return None

    def _mark(self, name, *args):
        """FIRSTANSWIRE1: one call to the recorder; measuring never breaks the window.

        Without a recorder the lookup on None fails like any other error: nothing happens.
        """
        try:
            return getattr(self._first, name)(*args)
        except Exception:
            return None

    def _first_text(self, cache):
        """Stamp each waiting turn whose reply row is among the rows just shown.

        Only a JARVIS row that did not fail is an answer; a failure or a Sistem notice cancels the turn. A gated
        turn never gets a reply row: its own row is the notice.
        """
        for turn in tuple(self._first_wait):
            shown, own = cache.get("reply:" + turn[6:]), cache.get(turn)
            if shown is None and (own is None or own[0].who != "Sistem"):
                continue
            self._first_wait.remove(turn)
            if shown is not None and shown[0].failed is False and shown[0].who == "JARVIS":
                self._mark("text_shown", turn, self._mark("now"))
            else:
                self._mark("cancel", turn)

    def _first_sound(self, job, index):
        """The device started on a chunk of job: the first sound of the turn that asked for it, once."""
        if not self._first_off and self._first_job is not None and self._first_job[0] == job:
            turn, self._first_job = self._first_job[1], None
            self._mark("sound_started", turn, self._mark("now"))

    def _step(self, name, *args, start=None, then=None):
        """Run one composer event; its effects go out only if all validate, and state commits only if all send.

        start/then (K21): step from a cut copy of the draft, and shape the state before its one commit.
        """
        try:
            c, out = composer.step(self._c if start is None else start, composer.event(name, *args))
            if type(out) is composer.Refusal:
                return self._refuse(out.reason)
            commands = [_command(e) for e in out]
            if getattr(self._service, "takes_send_id", False) is True:  # else as before NITROONCE1
                for d in commands:
                    if d["name"] == "send_text":
                        d["send_id"] = self._draft_id(d["text"])
            if commands and self._link != "ok":  # the last view, not a stale good one, decides
                return self._refuse("link_unreachable")
            for d in commands:
                checked = port.validate(d, self._vm)
                if type(checked) is port.Refusal:
                    return self._refuse(checked.reason)
            for d in commands:
                refused = self._send(d)
                if refused is not None:
                    return refused
            if any(d["name"] == "talk_start" for d in commands):
                self._t0 = self._clock()
            self._commit(c if then is None else then(c))
            return None
        except Exception:
            return self._refuse("internal")

    def _draft_id(self, text):
        """NITROONCE1: the id of this draft's send. A second press on the same text gives the same id."""
        if self._sent is None or self._sent[0] != text:
            self._sent = (text, QUuid.createUuid().toString(QUuid.StringFormat.Id128))
        return self._sent[1]

    def _arrived(self, vm):
        """NITROONCE1: a send whose answer was lost and that the service did accept: its draft goes, silently.

        NITROONCE1FIX: told by the service, never guessed from a row's words: the draft goes only when the id of
        that very send stands in this device's sent_ids. A service that tells none (None) clears nothing."""
        if self._lost is None or type(vm.newer) is not int or vm.newer != 0:
            return
        sent, draft = self._lost
        c = self._c
        if c.state != composer.TYPING or c.text != draft:
            return
        if self._dict is not None and self._dict.composer_state() is not None:
            return
        accepted = getattr(vm, "sent_ids", None)
        if type(accepted) is not tuple or sent not in accepted:
            return
        s = self._cut()
        after, out = composer.step(c if s is None else composer.replace(c, text=s.head), composer.event("send"))
        if type(out) is composer.Refusal:
            return
        self._sent = self._lost = None
        self._commit(after if s is None else self._rest(after, s.rest))
        self._d3.cancel()
        self._notify_composer()
        if type(self.last_refusal) is port.Refusal and self.last_refusal.reason == "service":
            self.last_refusal = None
            self.lastRefusalChanged.emit()

    def _rest(self, sent, rest):
        """Only on success: the rest stays, nothing else goes out until the next Gönder."""
        self._caret, self._cursor = 0, (0, 0)  # QML's sync() moves the caret unreported: the stored one must follow
        return composer.replace(sent, state=composer.TYPING if rest else composer.EMPTY, text=rest)

    @Slot(str)
    def textEdited(self, text):
        self._caret = None  # the user's edit: a spent dictation caret must not move the caret again
        self._d3.edited(text)
        self._step("text_edited", text)
        self._notify_composer()

    @Slot()
    def send(self):
        self._first_at = self._mark("now") if self._first_key is None else self._first_key
        try:
            return self._send_draft()
        finally:
            self._first_at = None

    def _send_draft(self):
        word = self._dict.composer_state() if self._dict is not None else None
        if word is not None:  # a dictation in flight: the draft is not finished
            return self._refuse(word)
        s = self._cut()
        if s is None:
            r = self._step("send")
        else:
            r = self._step("send", start=composer.replace(self._c, text=s.head), then=lambda sent: self._rest(sent, s.rest))
        if r is None:
            self._d3.cancel()  # DICTATE3AFIX C3: only a send that took ends the key's review or edit
            self._notify_composer()
        return r

    def _cut(self):
        """The head/rest split of an over-long draft (K21), else None."""
        c = self._c
        if composer.send_reason(c) != "too_long":
            return None
        s = draft_split.split_head(c.text)
        return s if composer.send_reason(composer.replace(c, text=s.head)) == "" else None

    def _hush(self):
        """KEYHUSH1: a talk press or Esc stops reading aloud; an active job (also between chunks) counts, silence sends nothing.

        The player stops here; the service's stop is only owed, so a slow service never stands in front of the press."""
        if getattr(self._player, "state", None) not in (speak_player.BUFFERING, speak_player.PLAYING):
            return
        self._play("stop")
        if self._speech_ok and self._link == "ok" and type(port.validate({"name": "speak_stop"}, self._vm)) is port.Command:
            self._stopOwed.emit(self._speak_n, self._service)

    def _stop_job(self, n, service):
        QThreadPool.globalInstance().start(lambda: self._stop_worker(n, service))

    def _stop_worker(self, n, service):
        """Worker thread: one try; the answer changes neither the link nor a notice."""
        try:
            if n == self._speak_n:
                service.send({"name": "speak_stop"})
        except Exception:  # nosec B110 - the player is silent already
            pass

    @Slot(str)
    def talkToggle(self, source):
        at = self._clock()  # the press's own time, before anything that may take long
        key = self._mark("now")
        if type(source) is str and source in dict_bind.SOURCES:  # an unknown source is no talk press
            self._hush()  # first, whatever dictation answers below
        if not self._dict_ok:  # DICTAVAIL1: no engine; a press that bypasses the dimmed control is a no-op
            if self._dict is not None:
                self._dict.ignored += 1
            return None
        if self._dict is None:
            return self._step("talk_toggle", source)
        # DICTATE3AFIX C5: every source shares the core's states; only the key is debounced and sends
        self._press = (at,)
        try:
            act = self._d3.press(self._dict.composer_state(), self._c.text, source == "hotkey")
        finally:
            self._press = None
        if source == "hotkey":
            if act == "send":
                self._first_key = key  # measured from the press, not from here
                try:
                    return self.send()  # exactly Gönder, with all its gates
                finally:
                    self._first_key = None
            if act != "toggle":
                self.noticesChanged.emit()  # "empty" shows its notice; the other answers only clear one
                return None
        try:
            if self._dict.available(self._dict_service):
                self._dict.toggle(source)
            else:
                self._dict.ignored += 1
        except Exception:  # nosec B110 - a press never raises into QML
            pass
        self._dict_tick()

    @Slot()
    def talkCancel(self):
        self._hush()
        if self._dict is None:
            return self._step("talk_cancel")
        back = None if self._d3.state == "edit" else self._d3.cancel()  # Esc while reading aloud leaves an edited draft alone
        self._dict.cancel()
        if type(back) is str and back != self._c.text:  # DICTATE3A: Esc gives back the pre-dictation text
            self._caret = None
            self._step("text_edited", back)
        self.noticesChanged.emit()
        self._dict_tick()

    @Slot(int, int)
    def composerCursor(self, cursor, sel_end):
        """The draft caret and selection end as TextEdit counts them (UTF-16 units); dictation inserts there."""
        self._cursor = (cursor, sel_end) if type(cursor) is int and type(sel_end) is int else None
        self._caret = None  # QML placed the caret; the model's offset is spent
        self._d3.caret(cursor, sel_end)
        self._notify_composer()

    def setDictation(self, mic_factory, has_service):
        """One DictBind over talk_flow with this window's own service; never sends."""
        try:
            self._insert = dict_bind.draft_insert  # dict_bind's own insert rules; view.py never imports it
            self._dict = dict_bind.DictBind(
                lambda on_draft: talk_flow.TalkFlow(mic_factory, self._service, self._clock, on_draft))
            self._dict_service = has_service is True and callable(getattr(self._service, "upload", None))  # LocalService has none
            self.dictChanged.emit()
        except Exception:  # nosec B110 - the window keeps working without dictation
            pass

    def _dict_tick(self):
        """Advance dictation on the last view; a draft goes into the composer, never sent."""
        b = self._dict
        if b is None:
            return
        try:
            b.tick(self._vm)
            added = b.take_draft()
            if type(added) is str and added:
                text, cur = self._c.text, self._cursor
                ins = self._insert
                new = ins.insert(text, _py_index(text, cur[0]), _py_index(text, cur[1]), added) if cur else ins.append(text, added)
                at = sum(2 if ord(ch) > 0xFFFF else 1 for ch in new.text[:new.cursor])  # back to UTF-16 units
                self._caret = at  # before the step: its composerChanged carries the caret QML moves to
                took = self._step("text_edited", new.text) is None
                self._cursor = (at, at) if cur else None
                if took:  # DICTATE3AFIX C6: a refused insert never arms review
                    self._d3.inserted(at)
            self._d3.sync(b.composer_state())
            ring = b.ring()
            listening = type(ring) is tuple and ring[:1] == ("listening",)
            self._levels = list(ring[1]) if listening else []
            now = (b.composer_state(), ring, b.notice())
            if now != self._dict_last:
                self._dict_last = now
                self._notify_composer(changed=True)
                self.noticesChanged.emit()
                self._update_status()
            else:
                self._notify_composer()  # e.g. cancel in review with the original text already showing
            self.dictChanged.emit() if listening or now[1] is None else None
            if now[0] is not None and not self._dict_timer.isActive():
                self._dict_timer.start()
            elif now[0] is None:
                self._dict_timer.stop()
        except Exception:  # nosec B110 - a tick never raises into Qt
            pass

    @Slot(str)
    def modeSet(self, mode):
        self._step("mode_set", mode)

    @Slot()
    def undoCorrections(self):
        self._step("undo_corrections")

    # FACEEXPORT1: an answer (.md) or one table (.xlsx, or .csv as the second choice) saved through the local window's save dialog.
    # The same "known shown entry only" rule as copyText; the remote (Nitro) window never writes to disk.
    _LOOPBACK = (LOCAL_ADDRESS, "::1")

    def setExporter(self, writer):
        """The shell's disk writer (path, text or .xlsx bytes) -> "kaydedildi" or a reason; anything else keeps export refused."""
        self._exporter = writer if callable(writer) else None

    def setPictureEncoder(self, encode):
        """BLOCKPNG1: the shell's encoder (image, "PNG" or "JPG", quality) -> bytes; without one a picture fails."""
        self._encode = encode

    def _export_local(self):
        return self._mode == "local" or (self._mode == "remote" and type(self._address) is str
                                         and self._address in self._LOOPBACK)

    def _export_available(self):
        try:
            return self._export_local() is True
        except Exception:
            return False

    exportAvailable = Property(bool, _export_available, notify=exportChanged)

    def export_text(self, entry_id):
        """The shown answer's markdown text for a .md file, or a Refusal."""
        out = self.copy_text(entry_id)
        return self._refuse("empty") if out == "" else out

    _TABLE_ENDS, _ANSWER_ENDS = (".xlsx", ".csv"), (".md", ".txt")   # any other name is refused, never filled with text
    _EXCEL_FAILED = "Excel dosyası yapılamadı; CSV seçerek kaydedebilirsin"

    def _shown_table(self, entry_id, block_index):
        """(head, rows) of one shown table block, each cell its plain text, or a Refusal."""
        try:
            if type(entry_id) is not str or type(block_index) is not int:
                return self._refuse("bad_entry")
            if entry_id == EARLIER_ID:
                return self._refuse("not_table")
            cached = self._cache.get(entry_id)
            if cached is None or not 0 <= block_index < len(cached[1]["blocks"]):
                return self._refuse("unknown_entry")
            block = cached[1]["blocks"][block_index]
            if block.get("t") != "table":
                return self._refuse("not_table")
            head, body = block.get("head") or [], list(block.get("rows") or [])
            if not head and not body:
                return self._refuse("empty_table")
            head, *body = [["".join(span["s"] for span in cell) for cell in line] for line in [head, *body]]
            return head, body
        except Exception:
            return self._refuse("internal")

    def export_table(self, entry_id, block_index):
        """One shown table block as RFC 4180 csv (header first, UTF-8 BOM), or a Refusal."""
        try:
            table = self._shown_table(entry_id, block_index)
            if isinstance(table, port.Refusal):
                return table
            head, body = table
            import csv  # noqa: PLC0415 - FACEEXPORT1: local, the module keeps its three import lines
            import io  # noqa: PLC0415
            out = io.StringIO()
            writer = csv.writer(out, lineterminator="\r\n", quoting=csv.QUOTE_ALL)   # a ";" reader still splits; _csv_safe guards each piece
            for line in ([head] if head else []) + body:
                writer.writerow([_csv_safe(cell) for cell in line])
            return "\ufeff" + out.getvalue()
        except Exception:
            return self._refuse("internal")

    def export_xlsx(self, entry_id, block_index):
        """TABLEXLSX2: one shown table block as .xlsx bytes, or a Refusal; "excel_..." when the build itself said no.
        Every cell is a text cell there, so nothing runs as a formula and _csv_safe is not needed."""
        try:
            table = self._shown_table(entry_id, block_index)
            if isinstance(table, port.Refusal):
                return table
            try:
                from jarvis.table_xlsx import Refused, table_bytes  # noqa: PLC0415 - the client pack ships without it
            except ImportError:
                return self._refuse("excel_unavailable")
            out = table_bytes(*table)
            return self._refuse("excel_" + out.reason) if isinstance(out, Refused) else out
        except Exception:
            return self._refuse("internal")

    @Slot(str, int, str, result=str)
    def exportSave(self, entry_id, block_index, url):
        """The save dialog's accepted file:// URL (-1: the answer, .md or .txt); "kaydedildi" or the refusal reason.
        A table goes out as Excel under a .xlsx name and as CSV under a .csv name; a refused Excel build is said."""
        try:
            path = self._dialog_path(url)
            if isinstance(path, port.Refusal):
                return path.reason
            if type(block_index) is not int:   # CDX F3: -1.0 or True from Python must not pass as an index
                return self._refuse("bad_entry").reason
            name = path.lower()   # must end in the ending itself: the writer reads "r.xlsm/" as r.xlsm, so that is refused
            if not name.endswith(self._ANSWER_ENDS if block_index == -1 else self._TABLE_ENDS):
                return self._refuse("export_bad_kind").reason
            if block_index == -1:
                data = self.export_text(entry_id)
            elif name.endswith(".xlsx"):
                data = self.export_xlsx(entry_id, block_index)
            else:
                data = self.export_table(entry_id, block_index)
            if isinstance(data, port.Refusal):
                return self._EXCEL_FAILED if data.reason.startswith("excel_") else data.reason
            return self._hand_over(path, data)
        except Exception:
            return self._refuse("internal").reason

    # V2NOTICETEXT1: what exportSave, pictureSave and attachFile return is a code; the line under the window is a
    # sentence. The window asks noticeText for it; the raw code is never shown.
    _NOTICE_PLAIN = ("kaydedildi", "eklendi", _EXCEL_FAILED)   # already sentences: shown as they are
    _NOTICE_FAILED = "İşlem yapılamadı"
    _NOTICE_TEXTS = {
        "export_local_only": "Kaydetme yalnız ana PC'de yapılır",
        "export_not_local": "Buraya kaydedilemez; bu bilgisayardaki bir klasörü seç",
        "export_bad_kind": "Bu dosya türüyle kaydedilemez; önerilen uzantıyı kullan",
        "export_unavailable": "Kaydetme şu an kullanılamıyor",
        "export_write_failed": "Dosya yazılamadı",
        "export_busy": "Dosya başka bir programda açık; kapatıp yeniden dene",
        "export_bad_text": "Kaydedilecek içerik okunamadı",
        "export_bad_path": "Dosya yolu geçersiz",
        "export_protected": "Bu klasöre kaydedilemez; başka bir klasör seç",
        "export_not_a_file": "Bu ad bir klasöre ait; başka bir ad seç",
        "bad_entry": "Kaydedilecek yanıt bulunamadı",
        "unknown_entry": "Bu yanıt artık ekranda yok",
        "not_table": "Burada kaydedilecek tablo yok",
        "empty_table": "Tablo boş, kaydedilmedi",
        "empty": "Yanıt boş, kaydedilmedi",
        "not_available": "Dosya ekleme şu an kullanılamıyor",
        "unavailable": "Dosya ekleme şu an kullanılamıyor",
        "busy": "Bir dosya ekleniyor; bitince yeniden dene",
        "file_not_local": "Yalnız bu bilgisayardaki bir dosya eklenebilir",
        "file_attach_failed": "Dosya eklenemedi",
        "upload_failed": "Dosya gönderilemedi",
        "file_bad_path": "Dosya yolu geçersiz",
        "file_protected": "Bu dosya korunan bir klasörde, eklenmedi",
        "file_kind": "Bu dosya türü eklenemez",
        "file_not_a_file": "Bu bir dosya değil",
        "file_linked": "Kısayol ya da bağlantı eklenemez; dosyanın kendisini seç",
        "file_too_big": "Dosya çok büyük, eklenmedi",
        "too_big": "Dosya çok büyük, eklenmedi",
        "file_empty": "Dosya boş, eklenmedi",
        "file_read_failed": "Dosya okunamadı",
        "internal": "Beklenmeyen bir hata oldu; yeniden dene",
    }

    @Slot(str, result=str)
    def noticeText(self, code):
        """The sentence for a save or attach result; a code the table does not know gets the general sentence."""
        if type(code) is not str:
            return self._NOTICE_FAILED
        if code in self._NOTICE_PLAIN:
            return code
        return self._NOTICE_TEXTS.get(code, self._NOTICE_FAILED)

    def _dialog_path(self, url):
        """The save dialog's file:// URL as a path, or a Refusal; only a local window saves."""
        if not self._export_local():
            return self._refuse("export_local_only")
        link = QUrl(url) if type(url) is str and url else QUrl()
        if not link.isValid() or not link.isLocalFile():
            return self._refuse("export_not_local")
        return link.toLocalFile()

    def _hand_over(self, path, data):
        """Give the data to the shell's writer; "kaydedildi" or the refusal reason."""
        writer = getattr(self, "_exporter", None)
        if writer is None:
            return self._refuse("export_unavailable").reason
        result = writer(path, data)
        if result != "kaydedildi":
            return self._refuse(result if type(result) is str and result else "export_write_failed").reason
        return result

    # BLOCKPNG1: a table or chart as a PNG or JPEG file. The window draws the block off the screen and hands that item
    # over (pictureGrab); the bytes are made here and wait for the save dialog. One job at a time: _picture is claimed
    # before anything is drawn, every end lets it go, and an answer for a job that is gone is dropped.
    PICTURE_SCALE = 2                       # times the size of the large view
    PICTURE_SIDE = 8000                     # px
    STILLS = 24                             # pictures kept in the chat; the oldest goes back to the live block
    PICTURE_BYTES = 20 * 1024 * 1024
    _PICTURE_ENDS = {"png": (".png",), "jpg": (".jpg", ".jpeg")}
    _PICTURE_LARGE = "Görsel çok büyük, kaydedilmedi"
    _PICTURE_FAILED = "Görsel hazırlanamadı"

    pictureBusy = Property(bool, lambda self: self._picture is not None, notify=pictureChanged)

    def _picture_end(self, sentence=""):
        """Let the job go; a sentence is said in the window."""
        self._picture = None
        self.pictureChanged.emit()
        if sentence:
            self._refuse("picture_too_large" if sentence == self._PICTURE_LARGE else "picture_failed")
            self.pictureFailed.emit(sentence)

    @Slot(str, int, str, result="QVariantMap")
    def pictureStart(self, entry_id, block_index, kind):
        """Claim the one job for a shown table or chart: {"block", "grain"} to draw, or {} (another job, a remote
        window, an unknown kind, no such block)."""
        try:
            if self._picture is not None or not self._export_local() or kind not in self._PICTURE_ENDS:
                return {}
            block = self.shownBlock(entry_id, block_index)
            if not block:
                return {}
            title = block["title"] if block["t"] == "chart" else ""
            name = _file_name(title) or ("grafik" if block["t"] == "chart" else "tablo")
            self._picture = {"kind": kind, "name": f"{name}.{kind}"}
            self.pictureChanged.emit()
            return {"block": block, "grain": self.PICTURE_SCALE}
        except Exception:
            self._refuse("internal")
            return {}

    def _grab(self, item, ratio):
        """The one grab of a drawn block (a download, a still in the chat); None when the picture would be too large."""
        wide, high = (-int(-side * self.PICTURE_SCALE // 1) for side in (item.width(), item.height()))
        if max(wide, high) > self.PICTURE_SIDE:
            return None
        return item.grabToImage(QSize(round(wide / ratio), round(high / ratio)))   # Qt multiplies it by ratio

    # ASIMAGE2: a table or chart he asked for as a picture stands in the chat as one still picture. It lives in memory
    # only. Until it is made, and whenever it cannot be made, Blocks.qml shows the live block.

    @Slot(str, int, result="QVariantMap")
    def stillOf(self, entry_id, block_index):
        """{"wanted", "url" ("" = none yet), "wide" (the column it was made for), "grain"} of one shown block."""
        key, block = (entry_id, block_index), self._shown_block(entry_id, block_index)
        if block is None or block.get("asPicture") is not True or key in self._live:
            return {"wanted": False, "url": "", "wide": 0, "grain": self.PICTURE_SCALE}
        still = self._stills.get(key) or {"url": "", "wide": 0}
        return {"wanted": True, "url": still["url"], "wide": still["wide"], "grain": self.PICTURE_SCALE}

    @Slot(str, int, QObject, float, float)
    def stillGrab(self, entry_id, block_index, item, ratio, column):
        """The drawn item of one wanted still, made for a reading column this wide; stillMade follows."""
        key = (entry_id, block_index)
        if not self.stillOf(entry_id, block_index)["wanted"]:
            return
        try:
            shot = self._grab(item, ratio)
            mark = object()                 # a shot its own connection holds is never freed, so that one gets only this
            job = {"block": self._shown_block(entry_id, block_index), "shot": shot, "wide": column, "mark": mark}
            shot.ready.connect(lambda: self._still_shot(key, mark))
            self._still_jobs[key] = job     # a newer grab of the same block wins
        except Exception:                   # too large, or not drawn: the live block stays
            self.showLive(entry_id, block_index)

    def _still_shot(self, key, mark):
        job = self._still_jobs.get(key)
        if job is None or job["mark"] is not mark:
            return
        del self._still_jobs[key]
        image = job["shot"].image()
        if image.isNull() or max(image.width(), image.height()) > self.PICTURE_SIDE:
            return self.showLive(*key)
        self._stills.pop(key, None)         # made again: it is the newest now
        oldest = next(iter(self._stills)) if len(self._stills) >= self.STILLS else None
        if oldest is not None:              # never more than that many at once
            self._live[oldest] = self._stills.pop(oldest)["block"]
            self._still_jobs.pop(oldest, None)
        self._stills[key] = {**job, "url": job["shot"].url().toString()}   # the url lives as long as the shot
        if oldest is not None:              # the news last: who hears it may call back
            self.stillMade.emit(*oldest)
        self.stillMade.emit(*key)

    @Slot(str, int)
    def showLive(self, entry_id, block_index):
        """"Canlı göster": this one block is live as long as it is shown as it is now."""
        key, block = (entry_id, block_index), self._shown_block(entry_id, block_index)
        if block is None or key in self._live:
            return
        self._live[key] = block
        self._stills.pop(key, None)
        self._still_jobs.pop(key, None)
        self.stillMade.emit(entry_id, block_index)

    @Slot(QObject, float)
    def pictureGrab(self, item, ratio):
        """The drawn item of the claimed job on a screen of this pixel ratio; pictureReady or pictureFailed follows."""
        job = self._picture
        if job is None or "shot" in job:
            return
        try:
            job["shot"] = None
            shot = self._grab(item, ratio)
            if shot is None:
                return self._picture_end(self._PICTURE_LARGE)
            job["shot"] = shot              # kept: the result dies with its last reference
            shot.ready.connect(lambda: self._picture_shot(job))
        except Exception:                   # nothing was saved, so the next click may try again
            self._picture_end(self._PICTURE_FAILED)

    def _picture_shot(self, job):
        """The pixels are here; the slow part (PNG or JPEG) runs in the pool, so the window stays usable."""
        if job is not self._picture:
            return
        try:
            image, encode, made = job["shot"].image(), self._encode, self._pictureMade
            how = ("PNG", -1) if job["kind"] == "png" else ("JPG", 92)
            if max(image.width(), image.height()) > self.PICTURE_SIDE:
                return self._picture_end(self._PICTURE_LARGE)
        except Exception:
            return self._picture_end(self._PICTURE_FAILED)

        def work():
            try:
                data = encode(image, *how)
            except Exception:
                data = None
            try:
                made.emit(job, data)
            except RuntimeError:            # the window is gone
                pass

        QThreadPool.globalInstance().start(work)

    @Slot(object, object)
    def _picture_made(self, job, data):
        if job is not self._picture:
            return
        if not data or not self._export_available():
            return self._picture_end(self._PICTURE_FAILED)
        if len(data) > self.PICTURE_BYTES:
            return self._picture_end(self._PICTURE_LARGE)
        job["data"], job["shot"] = data, None
        self.pictureReady.emit(job["name"], job["kind"])

    @Slot(str, result=str)
    def pictureSave(self, url):
        """The save dialog's accepted file:// URL for the waiting picture; "kaydedildi" or the refusal reason."""
        job = self._picture
        if job is None or "data" not in job:
            return self._refuse("bad_entry").reason
        self._picture_end()                 # taken: a second accept finds nothing
        try:
            path = self._dialog_path(url)
            if isinstance(path, port.Refusal):
                return path.reason
            if not path.lower().endswith(self._PICTURE_ENDS[job["kind"]]):
                return self._refuse("export_bad_kind").reason
            return self._hand_over(path, job["data"])
        except Exception:
            return self._refuse("internal").reason

    @Slot()
    def pictureDrop(self):
        """The dialog was cancelled, or the window can draw no more."""
        if self._picture is not None:
            self._picture_end()

    # CHATFILEUI1: "Aç" / "İndir" on a file chip under a reply. The view checks the click and signals the shell; the
    # file itself, its path and the machine it opens on are the shell's. The index is the chip's place in the row.
    _OUTPUT_OPEN = (".md", ".docx", ".xlsx")  # the other kinds are only saved
    _OUTPUT_NOTICES = {  # the raw code is never shown
        "opened": "Açıldı",
        "saved": "İndirilenler içindeki JARVIS klasörüne kaydedildi",
        "gone": "Dosya artık yok",
        "too_large": "Dosya çok büyük",
        "no_link": "Bağlantı yok",
        "already_open": "Önce açık kartı kapat",
    }
    _OUTPUT_FAILED = "İşlem yapılamadı"

    def setOutputReady(self, ready):
        """The shell says it can open and save reply files; only identity True shows the buttons."""
        ready = ready is True
        if ready != self._output_ready:
            self._output_ready = ready
            self.outputAvailableChanged.emit()

    outputAvailable = Property(bool, lambda self: self._output_ready, notify=outputAvailableChanged)
    outputOpenKinds = Property("QVariantList", lambda self: list(self._OUTPUT_OPEN), constant=True)
    outputNotice = Property("QVariantMap", lambda self: dict(self._output_notice), notify=outputNoticeChanged)

    def _set_output_notice(self, notice):
        if notice != self._output_notice:
            self._output_notice = notice
            self.outputNoticeChanged.emit()

    def _output_chip(self, entry_id, index):
        """The shown reply row's file chip at index, or a Refusal."""
        if type(entry_id) is not str or type(index) is not int:
            return self._refuse("bad_entry")
        cached = self._cache.get(entry_id)
        if cached is None or not 0 <= index < len(cached[1]["chips"]):
            return self._refuse("unknown_entry")
        chip = cached[1]["chips"][index]
        if not entry_id.startswith("reply:") or chip["kind"] != "file" or chip["origin"] or chip["attachmentId"]:
            return self._refuse("not_output")  # an attachment, not a file JARVIS made
        return chip

    def _output_card(self, entry_id, index, chip):
        """E2WIRE1: "Aç" on a .md file in this PC's own window asks the service for the card first. False: the service
        said no and the shell opens the file as before; None: the card is open; else the Refusal, said under the row."""
        if not self._own_window() or not str(chip["name"]).lower().endswith(".md"):
            return False
        refused = self._submit(("holo", "open"), {"name": "view_open", "entry_id": entry_id, "index": index}, "view_busy")
        if refused is None:
            return None
        # E2WIRE1RL: "service" is no answer, so the card may be open already: the shell would show the file twice
        said = {"already_open": "already_open", "service": "no_link"}.get(refused.reason)
        if said is None:
            return False
        self._set_output_notice({"entryId": entry_id, "index": index, "text": self._OUTPUT_NOTICES[said]})
        return refused

    def _output_ask(self, signal, entry_id, index, kinds=None):
        try:
            chip = self._output_chip(entry_id, index)
            if isinstance(chip, port.Refusal):
                return chip
            if not self._output_ready:
                return self._refuse("not_available")
            if self._link != "ok":
                return self._refuse("no_link")
            if kinds is not None and not str(chip["name"]).lower().endswith(kinds):
                return self._refuse("not_openable")
            self._set_output_notice({})  # the last result's line goes with a new click
            card = self._output_card(entry_id, index, chip) if signal is self.outputOpenRequested else False
            if card is not False:
                return card
            signal.emit(entry_id, index)
            return None
        except Exception:
            return self._refuse("internal")

    @Slot(str, int)
    def outputOpen(self, entry_id, index):
        """Aç: .md, .docx and .xlsx only. None when the card opened or the shell was asked, else the Refusal recorded."""
        return self._output_ask(self.outputOpenRequested, entry_id, index, self._OUTPUT_OPEN)

    @Slot(str, int)
    def outputSave(self, entry_id, index):
        """İndir. None when the shell was asked, else the Refusal recorded."""
        return self._output_ask(self.outputSaveRequested, entry_id, index)

    @Slot(str, int)
    def outputPlace(self, entry_id, index):
        """Klasörde göster. None when the shell was asked, else the Refusal recorded."""
        return self._output_ask(self.outputPlaceRequested, entry_id, index)

    def outputResult(self, entry_id, index, code):
        """The shell's answer to one request, on the UI thread: one line under that row's chips, by a known code."""
        try:
            chip = self._output_chip(entry_id, index)
            if isinstance(chip, port.Refusal):
                return chip
            text = self._OUTPUT_NOTICES.get(code, self._OUTPUT_FAILED) if type(code) is str else self._OUTPUT_FAILED
            self._set_output_notice({"entryId": entry_id, "index": index, "text": text})
            return None
        except Exception:
            return self._refuse("internal")

    # CHATFILEWIRE1: the picture of an .svg chip. QML asks once per chip on the screen; the shell answers with the id of
    # a finished picture or with a code.
    _PICTURE_KIND = ".svg"
    _PICTURE_TEXTS = {"gone": "Dosya artık yok", "too_large": "Dosya çok büyük", "no_link": "Bağlantı yok"}
    _CHIP_PICTURE_FAILED = "Resim gösterilemiyor, indirebilirsin"
    _PICTURES_MAX = 8  # svg_paint.MAX_PICTURES; also the most asks that wait at once (the rest ask again)

    outputPictures = Property("QVariantMap", lambda self: {k: dict(v) for k, v in self._pictures.items()},
                              notify=outputPicturesChanged)

    @Slot(str, int)
    def outputPictureAsk(self, entry_id, index):
        """Asked by a drawn chip, not by the user: a call that asks for nothing new is dropped without a word."""
        try:
            chip = self._output_chip(entry_id, index)
            if isinstance(chip, port.Refusal) or not str(chip["name"]).lower().endswith(self._PICTURE_KIND):
                return
            key = f"{entry_id}#{index}"
            if not self._output_ready or self._link != "ok" or key in self._pictures_asked:
                return
            if key in self._pictures and self._pictures[key].get("text") != self._PICTURE_TEXTS["no_link"]:
                return  # answered; only a lost link is worth another try
            if len(self._pictures_asked) >= self._PICTURES_MAX:
                return
            self._pictures_asked.add(key)
            self.outputPictureRequested.emit(entry_id, index)
        except Exception:
            self._refuse("internal")

    def outputPictureResult(self, entry_id, index, picture, code=None):
        """The shell's answer, on the UI thread: a picture's id, or None and a code. A code never becomes text."""
        try:
            key = f"{entry_id}#{index}"
            self._pictures_asked.discard(key)
            chip = self._output_chip(entry_id, index)
            if isinstance(chip, port.Refusal):  # the row is gone; a chip that found the queue full may ask now
                self.outputPicturesChanged.emit()
                return chip
            if type(picture) is str and len(picture) == 32 and set(picture) <= set("0123456789abcdef"):
                answer = {"source": "image://ciktilar/" + picture}
            else:
                answer = {"text": self._PICTURE_TEXTS.get(code, self._CHIP_PICTURE_FAILED) if type(code) is str
                          else self._CHIP_PICTURE_FAILED}
            self._pictures.pop(key, None)
            self._pictures[key] = answer
            if len(self._pictures) > self._PICTURES_MAX:
                del self._pictures[next(iter(self._pictures))]
            self.outputPicturesChanged.emit()
            return None
        except Exception:
            return self._refuse("internal")

    def runAside(self, work, done):
        """work() on a pool thread, then done(its result) on the Qt thread; done(None) when work raised."""
        QThreadPool.globalInstance().start(lambda: self._aside_worker(work, done))

    def _aside_worker(self, work, done):
        try:
            result = work()
        except Exception:
            result = None
        try:
            self._asideDone.emit(lambda: done(result))
        except Exception:  # the view is already gone
            return

    def _aside_answer(self, finish):
        try:
            finish()
        except Exception:
            self._refuse("internal")

    # FILEATT1: "Dosya ekle" - the local window's open dialog hands one file:// URL; the shell's reader checks the
    # path, reads at most the blob cap and uploads it as a draft chip. The remote (Nitro) window never reads disk.
    def setFileAttacher(self, attacher):
        """The shell's reader (path, service) -> "eklendi" or a reason; anything else keeps file attach off."""
        self._file_attacher = attacher if callable(attacher) else None
        self._update_attach()

    fileAttachAvailable = Property(bool, lambda self: self._file_ok, notify=fileAttachAvailableChanged)

    @Slot(str, result=str)
    def attachFile(self, url):
        """The open dialog's accepted file:// URL; "eklendi" or the refusal reason. One attach at a time."""
        try:
            if not self._file_ok:
                return self._refuse("not_available").reason
            if self._file_busy or self._shot_busy:
                return self._refuse("busy").reason
            link = QUrl(url) if type(url) is str and url else QUrl()
            if not link.isValid() or not link.isLocalFile() or not link.toLocalFile():   # FILEATT1FIX: bare file://
                return self._refuse("file_not_local").reason
            self._file_busy = True
            try:
                result = self._file_attacher(link.toLocalFile(), self._service)
            finally:
                self._file_busy = False
            if result != "eklendi":
                return self._refuse(result if type(result) is str and result else "file_attach_failed").reason
            return result
        except Exception:
            return self._refuse("internal").reason

    def copy_text(self, entry_id):
        """The shown row's plain text, or a Refusal (the id is an opaque key)."""
        try:
            if type(entry_id) is not str:
                return self._refuse("bad_entry")
            if entry_id == EARLIER_ID:
                return self._refuse("not_text")
            text = self._texts.get(entry_id)
            return text if type(text) is str else self._refuse("unknown_entry")
        except Exception:
            return self._refuse("internal")

    @Slot(str, result=str)
    def copyText(self, entry_id):
        out = self.copy_text(entry_id)
        if type(out) is not str or not out:
            return ""                                    # an empty text never overwrites what the user copied
        self.copyRequested.emit(out)
        return out

    def copy_block(self, entry_id, block_index):
        """One shown code block's plain text, or a Refusal."""
        try:
            if type(entry_id) is not str or type(block_index) is not int:
                return self._refuse("bad_entry")
            if entry_id == EARLIER_ID:
                return self._refuse("not_text")
            cached = self._cache.get(entry_id)           # the shown rows' own dicts: what Blocks.qml draws
            if cached is None or not 0 <= block_index < len(cached[1]["blocks"]):
                return self._refuse("unknown_entry")
            block = cached[1]["blocks"][block_index]
            if block["t"] != "code" or not block["text"]:
                return self._refuse("not_text")
            return block["text"]
        except Exception:
            return self._refuse("internal")

    @Slot(str, int, result=bool)
    def copyBlock(self, entry_id, block_index):
        out = self.copy_block(entry_id, block_index)
        if type(out) is not str or not out:
            return False
        self.copyRequested.emit(out)
        return True

    def _shown_block(self, entry_id, block_index):
        """The shown rows' own dict of one block (what Blocks.qml draws), or None."""
        if type(entry_id) is not str or type(block_index) is not int or entry_id == EARLIER_ID:
            return None
        cached = self._cache.get(entry_id)
        if cached is None or not 0 <= block_index < len(cached[1]["blocks"]):
            return None
        return cached[1]["blocks"][block_index]

    def copy_table(self, entry_id, block_index):
        """One shown table, or a chart's numbers, as tab-separated text with the head first, or a Refusal."""
        try:
            block = self._shown_block(entry_id, block_index)
            if block is not None and block["t"] == "chart":   # labels first, one column for each series
                series = block["series"]
                head = [""] + [s["name"] for s in series]
                body = [[label] + [_tab_number(s["values"][i]) for s in series] for i, label in enumerate(block["labels"])]
            else:
                table = self._shown_table(entry_id, block_index)
                if isinstance(table, port.Refusal):
                    return table
                head, body = table
            return "\n".join("\t".join(_tab_cell(cell) for cell in line) for line in ([head] if head else []) + body)
        except Exception:
            return self._refuse("internal")

    @Slot(str, int, result=bool)
    def copyTable(self, entry_id, block_index):
        out = self.copy_table(entry_id, block_index)
        if type(out) is not str or not out.strip():
            return False
        self.copyRequested.emit(out)
        return True

    @Slot(str, int, result="QVariantMap")
    def shownBlock(self, entry_id, block_index):
        """BLOCKVIEW1: the table or chart the large view draws; {} once its row has left the shown list."""
        try:
            block = self._shown_block(entry_id, block_index)
            return dict(block) if block is not None and block["t"] in ("table", "chart") else {}
        except Exception:
            return {}

    @Slot(str)
    def linkActivated(self, url):
        """Only re-emits an http(s) URL as linkRequested; QML and this object open nothing."""
        try:
            if type(url) is str and url.startswith(("http://", "https://")):
                self.linkRequested.emit(url)
            else:
                self._refuse("bad_link")
        except Exception:
            self._refuse("internal")

    # --- properties --------------------------------------------------------------------------------------

    def _can_ask_again(self):
        """NITROONCE1: only a window whose key the Predator refused, over a service that can ask once more.

        NITROONCE1FIX: and only while that service has an ask left; a press that would do nothing is not offered."""
        left = getattr(self._service, "can_ask_again", None)
        return (type(self._reason) is str and self._reason == "unpaired" and type(self._mode) is str
                and self._mode == "remote" and callable(getattr(self._service, "ask_again", None))
                and (not callable(left) or left() is True))

    def _notice_map(self):
        """face.notices with the dictation notice first."""
        out = {}
        try:
            shown = self._dict.notice() if self._dict is not None else None
            if type(shown) is dict:
                out[shown["id"]] = dict(shown)
            if self._d3.note:  # DICTATE3A: the key pressed on an empty draft
                out["dict3"] = {"id": "dict3", "kind": "info", "strong": "", "text": self._d3.note, "mono": "",
                                "tail": "", "actions": [], "actionLabel": "", "actionId": ""}
        except Exception:  # nosec B110 - the other notices still show
            pass
        if self._status_hint:  # NITROWORD1: why the Predator's answer is no use, instead of the network words
            again = self._can_ask_again()
            out["link"] = {"id": "link", "kind": "info", "strong": "", "text": self._status_hint, "mono": "",
                           "tail": "", "actions": [], "actionLabel": "Yeniden dene" if again else "",
                           "actionId": LINK_RETRY if again else ""}
        out.update({k: dict(v) for k, v in self._notices.items() if k not in out})
        if self._restart_note:  # SETTINGS1FIX2: the pairing screen closed with the pairing; it stands over the talk
            out["restart"] = {"id": "restart", "kind": "info", "strong": "", "mono": "", "tail": "", "actions": [],
                              "text": "Eşleşti. Ekran görüntüsü için JARVIS'i yeniden başlat.", "actionLabel": "",
                              "actionId": ""}
        return out

    def _composer_map(self):
        try:
            c, now = self._c, self._clock()
            listening = c.state == composer.LISTENING and self._t0 is not None and now is not None
            v = composer.view(c, now - self._t0 if listening else None)
            out = {"state": c.state, "dictStep": self._dict_step(), "text": c.text,
                    "canSend": v.can_send, "sendReason": v.send_reason,
                    "talkLabel": v.talk_label, "elapsed": -1 if v.elapsed_seconds is None else v.elapsed_seconds,
                    "mode": c.mode, "corrections": [list(p) for p in c.corrections], "splitNote": ""}
            s = self._cut()
            if s is not None:  # K21: Gönder sends the first part and keeps the rest
                out.update({"canSend": True, "sendReason": "",
                            "splitNote": f"Uzun metin · {s.parts} parça · Gönder ilk parçayı yollar"})
            word =self._dict.composer_state() if self._dict is not None else None
            if word is not None:  # dictation's word wins while it is not None, and Send waits for it
                out.update({"state": word, "canSend": False, "sendReason": word})
            if self._caret is not None:
                out["caret"] = self._caret  # UTF-16 offset after a dictated insert
            return out
        except Exception:
            return {"state": "empty", "dictStep": "idle", "text": "", "canSend": False,
                    "sendReason": "internal", "talkLabel": "Konuş",
                    "elapsed": -1, "mode": "yazili", "corrections": [], "splitNote": ""}

    def _pair_map(self):
        f = self._form
        return {"address": f.address, "port": f.port, "code": f.code, "name": f.name, "status": f.status,
                "message": f.message, "errors": dict(f.errors), "canSubmit": f.can_submit}

    tokens = Property("QVariantMap", lambda self: dict(self._tokens), constant=True)  # flat: a copy suffices
    pair = Property("QVariantMap", _pair_map, notify=pairChanged)
    pairCode = Property("QVariantMap", lambda self: pair_show.view(self._shown, self._clock()), notify=pairCodeChanged)
    rows = Property(QObject, lambda self: self._rows, constant=True)
    composer = Property("QVariantMap", _composer_map, notify=composerChanged)
    link = Property(str, lambda self: self._link, notify=linkChanged)
    status = Property("QVariantMap", lambda self: dict(self._status), notify=statusChanged)  # {word, tone}
    talkAvailable = Property(bool, lambda self: self._dict is not None and self._dict.available(self._dict_service),
                             notify=dictChanged)
    # DICTAVAIL1: False only while the service says it has no STT engine; Konuş then stays shown, dimmed and inert
    talkReady = Property(bool, lambda self: self._dict_ok, notify=dictChanged)
    talkHint = Property(str, lambda self: "" if self._dict_ok else NO_ENGINE_HINT, notify=dictChanged)
    def _fetch(self, job, index):
        """QtOutput's source: one chunk through A's fetch path, bytes or a Refusal (QtOutput checks the bytes)."""
        fetch = getattr(self._service, "fetch_speech", None)
        if not callable(fetch):
            return port.Refusal("no_engine")
        if type(self._mode) is str and self._mode == "local":
            return fetch(port.LOCAL_DEVICE, job, index)
        return fetch(job, index)

    def _play(self, name, *args):
        """One Player call; speaking then follows sustur_visible. Never raises."""
        try:
            getattr(self._player, name)(*args)
            now = self._player.sustur_visible() is True
        except Exception:
            return  # no player yet, or a failed adapter: speaking keeps its value
        if now != self._speaking:
            self._speaking = now
            self.speakingChanged.emit()

    def _speech(self, vm):
        """FACESPEAKBIND1A2: the shared flag, this device's private speech field, then a new answer."""
        try:
            ok = getattr(vm, "speech_available", None) is True and callable(getattr(self._service, "fetch_speech",
                                                                                    None))
            if ok != self._speech_ok:
                self._speech_ok = ok
                self.speechChanged.emit()
                if not ok:
                    self._play("stop")
            self._feed(getattr(vm, "speech", None))
            self._auto(vm)
        except Exception:
            pass  # speech never turns a good view into a link failure

    def _feed(self, sp):
        if not port.is_canonical_speech(sp):
            self._play("stop")  # the input contract: anything else starts nothing
            return
        job = sp["job"] if sp else ""
        if job != self._speak_job:
            first, self._speak_job, self._speak_fed = self._speak_job is None, job, 0
            if job:  # "" is the gap before the asked job
                turn, self._first_next = self._first_next, None
                if not first:
                    self._speak_due = max(0, self._speak_due - 1)
            listening = getattr(self._c, "state", None) == composer.LISTENING
            if first or not job or not self._speech_ok or listening or sp["state"] not in ("running", "done"):
                return  # a job already there on the first view is an old reading
            if turn is not None:
                self._first_job = (job, turn)
            self._play("new_job", job)
        if job and job == self._player.job_id:
            if sp["state"] not in ("running", "done"):
                self._play("stop")
                return
            for index in range(self._speak_fed, sp["ready"]):
                self._play("chunk_ready", job, index)
            self._speak_fed = max(self._speak_fed, sp["ready"])

    @staticmethod
    def _vm_ids(vm):
        """K77: the exact-str entry ids of a snapshot's Row rows, in order."""
        return [r.entry_id for r in (getattr(vm, "rows", None) or ()) if type(r) is port.Row and type(r.entry_id) is str]

    def _auto(self, vm):
        """FACECILA4D K74: read aloud only the reply row bound to the turn this device last sent, once.

        No other row is read: no older answer, no other device's answer, no row a page reset or a stale
        snapshot shows again. While this device's page is not the newest (newer > 0) nothing is decided;
        the reply is read when the newest page shows it. A failure reply spends the turn, reads nothing.
        K77: a full newest window that shows no row of the turn and no longer shows its anchor has evicted the
        reply (it sits right after its input row); the turn is spent unread, a wider window never reads it.
        Anchor eviction is the spend proof. The anchor is the newest non-note row before the send; a send from an
        older page or an empty history has none, so the first newest page that shows the turn's input row sets it
        to the non-note row before that input, else to the input itself (F2).
        Limits: a full window of newer rows that arrives before the input is logged also pushes the anchor out
        and spends the turn - its reply is shown, not read (F1, K41 decision B). A turn with no anchor whose rows
        no newest page showed stays armed, so a wider window can still read its reply once. A newest-page
        snapshot cached before showOlder can still read the right reply once (F3). Only an exact int newer 0
        decides (F4); the reply is one port.Row with the exact str id (F5, F6). A shown turn stays armed."""
        turn, newer = self._await_turn, getattr(vm, "newer", 0)
        if turn is None or type(newer) is not int or newer != 0:  # F4: True / 1.0 are no newest page
            return None
        rid = "reply:" + turn[6:]
        rows = getattr(vm, "rows", None) or ()
        hit = [r for r in rows if type(r) is port.Row and type(r.entry_id) is str and r.entry_id == rid]  # A4, F6
        if vm is self._auto_stale:
            return None
        if not hit:
            seen, window = self._vm_ids(vm), getattr(vm, "window", None)
            full = port.WINDOW_ROWS.get(window, 0) if type(window) is str else 0
            if turn in seen or "note:" + turn[6:] in seen:  # a shown turn stays armed
                if self._await_anchor is None and turn in seen:  # F2: only a turn sent with no row before it
                    # the row before the turn's input (a stale snapshot still shows it), else the input itself
                    i = seen.index(turn)
                    self._await_anchor = next((x for x in reversed(seen[:i]) if not x.startswith("note:")), turn)
            elif full and len(seen) >= full and self._await_anchor is not None and self._await_anchor not in seen:
                self._await_turn = None  # K77: the reply fell off the newest page; it is never read
            return None
        prev = self._answer_id
        self._await_turn = None  # one reply row per turn: it triggers once
        self._set_answer(rid)
        # FIRSTANSWIRE1FIX: the view that shows the reply is newer than every request accepted before the turn was sent,
        # so only later ones can be unseen (a job that a newer one replaced between two views never shows)
        self._speak_due = min(self._speak_due, self._speak_since)
        if self._c.mode == "sesli" and self._link == "ok" and self._c.state != composer.LISTENING and self.speechAvailable:
            # A1: a row that is no JARVIS answer (a failure reply) is skipped silently, no refusal the user never caused
            # F5: exactly one row, so the failed check and port._phone_entry below judge the same row
            if len(hit) != 1 or hit[0].failed is not False or type(port.validate({"name": "speak_request", "entry_id": rid}, vm)) is not port.Command:
                return None
            alone = self._speak_due == 0  # else the next new job can be a hand request's: the turn gets no sound number
            out = self.speakEntry(rid)
            self._first_next = turn if out is None and alone else None
            # F4: a JARVIS row in this snapshot the service no longer shows (a page command was newer): keep the turn
            if getattr(out, "reason", None) == "unknown_entry" and port._phone_entry(rid, vm):
                self._await_turn, self._auto_stale = turn, vm
                self._set_answer(prev)
        return None

    @Slot(str)
    def speakEntry(self, entryId):
        """Read one JARVIS answer aloud on this device; nothing when speech is unavailable (K41)."""
        if not self._speech_ok:
            return None
        if self._link != "ok":
            return self._refuse("link_unreachable")
        d = {"name": "speak_request", "entry_id": entryId}
        checked = port.validate(d, self._vm)
        if type(checked) is port.Refusal:
            return self._refuse(checked.reason)
        self._speak_n += 1
        self._first_next = None  # reading aloud by hand is not a turn's first sound; _auto sets its own turn after this
        return self._send(d)

    @Property(int, notify=newerChanged)
    def newer(self):  # FACECILA4D K72: rows below this device's page; > 0 means paged, 0 is the newest
        return self._newer

    @Property(str, notify=answerIdChanged)
    def answerId(self):  # FACECILA4D K74: the reply row bound to the turn this device last sent; "" for none
        return self._answer_id

    def _set_answer(self, entry_id):
        if entry_id != self._answer_id:
            self._answer_id = entry_id
            self.answerIdChanged.emit()

    def _page_click(self, name):
        """F3: a click that would change nothing (the newest page asked for the newest, nothing older to fold) sends
        nothing and changes no state; whether this device pages is the service's (K72: newer > 0)."""
        vm = self._vm
        rows = getattr(vm, "rows", None) or ()
        if name == "show_newest" and self._newer == 0 and not self._older_sent:
            return None
        window = getattr(vm, "window", None)
        full = port.WINDOW_ROWS.get(window, 0) if type(window) is str else 0  # A3: an unhashable window never raises
        if name == "show_older" and self._folded == 0 and len(rows) < full:
            return None
        d = {"name": name}
        if self._link == "ok" and type(port.validate(d, vm)) is port.Command:
            out = self._send(d)
            if out is None:  # F6: a showNewest before the next refresh is not dropped
                # A2: an accepted page command makes the next answer a new decision, even on the same view object
                self._older_sent, self._auto_stale = name == "show_older", None
            return out
        return None

    @Slot()
    def showOlder(self):
        """FACECILA4C: page this device's view (show_older); no fields."""
        return self._page_click("show_older")

    @Slot()
    def showNewest(self):
        """FACECILA4C: page this device's view (show_newest); no fields."""
        return self._page_click("show_newest")

    @Property(int, notify=foldedChanged)
    def folded(self):
        return self._folded

    @Slot()
    def stopSpeaking(self):
        """Sustur: playback stops here at once, then the service stops the job."""
        self._play("stop")
        d = {"name": "speak_stop"}
        if self._speech_ok and self._link == "ok" and type(port.validate(d, self._vm)) is port.Command:
            return self._send(d)
        return None

    speechAvailable = Property(bool, lambda self: self._speech_ok, notify=speechChanged)
    speaking = Property(bool, lambda self: self._speaking, notify=speakingChanged)
    readAloudAvailable = Property(bool, lambda self: self._speech_ok, notify=speechChanged)  # Sesli oku follows speech
    ring = Property(str, lambda self: self._ring, notify=ringChanged)
    pane = Property("QVariantMap", lambda self: dict(self._pane), notify=paneChanged)  # {tab}
    board = Property("QVariantMap", lambda self: dict(self._board), notify=boardChanged)
    conveyor = Property("QVariantMap", lambda self: dict(self._conveyor), notify=conveyorChanged)  # FACECONVCTL1
    remaining = Property("QVariantMap", lambda self: dict(self._remaining), notify=remainingChanged)
    jobs = Property("QVariantMap", lambda self: dict(self._jobs), notify=jobsChanged)  # FACEJOBS1
    jobDetail = Property("QVariantMap", lambda self: {k: dict(v) for k, v in self._job_detail.items()},
                         notify=jobDetailChanged)  # AC3UI1
    warm = Property("QVariantMap", lambda self: dict(self._warm), notify=warmChanged)  # E1SHOW1: {on, minutes} or {}
    holoView = Property("QVariantMap", lambda self: dict(self._holo), notify=holoViewChanged)
    alert = Property("QVariantMap", lambda self: dict(self._alert), notify=alertChanged)  # E3VIEW1: _alert_map
    brain = Property("QVariantMap", lambda self: dict(self._brain), notify=brainChanged)  # BRAINPICK3B: _brain_map
    brainNotice = Property(str, lambda self: self._brain_notice, notify=brainNoticeChanged)
    proposals = Property("QVariantList", lambda self: [dict(p) for p in self._proposals],
                         notify=proposalsChanged)  # REMAININGADD1Q
    remainingNotice = Property(str, lambda self: self._remaining_notice, notify=remainingNoticeChanged)  # REMAININGADD1Q
    topics = Property("QVariantMap", lambda self: {k: [dict(i) for i in v] if k == "items" else v for k, v in self._topics.items()},
                      notify=topicsChanged)  # items copied too: they are topicOpen's allow-list (flat dicts from to_face)
    cards = Property("QVariantMap", lambda self: {k: dict(v) for k, v in self._cards.items()}, notify=cardsChanged)
    notices = Property("QVariantMap", lambda self: self._notice_map(), notify=noticesChanged)
    recapAvailable = Property(bool, lambda self: self._flags["recap"], notify=flagsChanged)
    topicSwitchAvailable = Property(bool, lambda self: self._flags["topic_switch"], notify=flagsChanged)
    startAvailable = Property(bool, lambda self: self._start_ok, notify=startAvailableChanged)
    attachAvailable = Property(bool, lambda self: self._attach_ok, notify=attachAvailableChanged)
    draftChips = Property("QVariantList", lambda self: [dict(d) for d in self._draft_chips], notify=draftChipsChanged)
    phoneReady = Property(bool, lambda self: self._phone_ready, notify=phoneReadyChanged)
    shotBusy = Property(bool, lambda self: self._shot_busy, notify=shotBusyChanged)
    shotQuestion = Property(str, lambda self: SHOT_QUESTION if self._shot_asks else "", notify=shotQuestionChanged)
    levels = Property("QVariantList", lambda self: list(self._levels), notify=dictChanged)
    lastRefusal = Property(str, lambda self: self.last_refusal.reason if self.last_refusal else "",
                           notify=lastRefusalChanged)
