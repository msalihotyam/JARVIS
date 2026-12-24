"""Display values for the conveyor tab, using only the supplied board and clock."""
from collections.abc import Mapping

from jarvis.face import conv_receipts, port, timefmt

_MAX_COUNT = 2**53  # Board counts fit within the exact integer range of a QML number.
_MAX_EPOCH = 4102444800  # Last epoch accepted by the time formatters.
_UNKNOWN = "bilinmiyor"
_STALE_AFTER = 300  # Seconds after which the board is marked "pano eski".
_STATES = {"ready": "hazır", "waiting": "bekliyor"}


def _get(values, key):
    try:
        if isinstance(values, Mapping):
            return values.get(key)
    except Exception:
        return None
    return None


def _count(value):
    return value if type(value) is int and 0 <= value <= _MAX_COUNT else None


def _number(value, ceiling):
    kind = type(value)
    if (kind is int or kind is float) and 0 <= value <= ceiling:
        return value
    return None


def _clean(value, limit=port.MAX_TEXT_CHARS):
    return port.clean(value, limit, newlines=False)


def _board_text(value, limit):
    if type(value) is str and len(value) <= port.MAX_TEXT_CHARS:
        return _clean(value, limit)
    return ""


def _or_unknown(text):
    return text if text.strip() else _UNKNOWN


def _count_text(count):
    return str(count) if count is not None else ""


def _updated_label(updated, stale, now, tz):
    if updated is None:
        return "unknown", "Veri yok"
    if now is not None:
        stale = stale or now - updated > 900 or updated > now + 60
    prefix = "Eski veri" if stale else "Çalışıyor"
    return ("stale" if stale else "ok"), f"{prefix} · {timefmt.ago(updated, now, tz)}"


def _usage_detail(plan, projected):
    parts = []
    if plan is not None:
        parts.append(f"plan çizgisi %{plan}")
    if projected is not None:
        parts.append(f"sıfırlanmada tahmin %{projected}")
    return " · ".join(parts)


def _reset_label(reset, now, tz):
    if reset is None or now is None:
        return ""
    return f"sıfırlanma {timefmt.day_clock(reset, tz)} · {timefmt.left(reset, now)}"


def _lanes(values, now):
    rows = []
    if type(values) is not list:
        return rows
    for lane in values:
        lane_id = _board_text(_get(lane, "id"), 40)
        if not lane_id.strip():
            continue
        since = _number(_get(lane, "since"), _MAX_EPOCH)
        age = timefmt.age(now - since) if now is not None and since is not None else ""
        model = " / ".join(text for text in (_board_text(_get(lane, key), 20) for key in ("model", "effort"))
                           if text.strip())
        rows.append({"id": lane_id, "title": _or_unknown(_board_text(_get(lane, "title"), 60)),
                     "model": _or_unknown(model), "doing": _or_unknown(_board_text(_get(lane, "doing"), 60)),
                     "age": _clean(_or_unknown(age))})
        if len(rows) == port.LANES_MAX:
            break
    return rows


def _queue(values):
    rows = []
    if type(values) is not list:
        return rows
    for item in values:
        if not isinstance(item, Mapping):
            continue
        state, waits = _get(item, "state"), _get(item, "wait_on")
        names = [_board_text(name, 40) for name in waits[:3]] if type(waits) is list else []
        names = [name for name in names if name.strip()]
        wait = f"bekliyor: {', '.join(names)}" if names else _board_text(_get(item, "why"), 80)
        rows.append({"title": _or_unknown(_board_text(_get(item, "title"), 60)),
                     "state": _STATES.get(state, _UNKNOWN) if type(state) is str else _UNKNOWN,
                     "wait": _clean(wait)})
        sid = _get(item, "id")
        if type(sid) is str and 1 <= len(sid) <= 64 and sid.isascii() and all(c.isalnum() or c in "_-" for c in sid):
            rows[-1]["id"] = sid  # FACECONVCTL1: the slice the row controls name
        if len(rows) == 8:
            break
    return rows


def _conveyor_label(values):
    alive = _get(values, "alive")
    parts = [("canlı" if alive else "durmuş")] if type(alive) is bool else []
    if _get(values, "paused") is True:
        parts.append("duraklatıldı")
    band = _board_text(_get(values, "band"), 40)
    if band.strip():
        parts.append(f"bant {band}")
    error = _board_text(_get(values, "error"), 100)
    if error.strip():
        parts.append(f"hata: {error}")
    return " · ".join(parts)


def _idle_label(maximum, running, queue):
    parts = []
    if maximum is not None and running is not None and maximum > running:
        parts.append(f"{maximum - running} hat boşta")
    if type(queue) is list:
        head = _board_text(next(iter(queue), None), 40)
        if head.strip():
            parts.append(f"sıradaki: {head}")
    return " · ".join(parts)


def to_face(values, now, tz=180) -> dict:
    """Convert plain board values into the conveyor tab's display contract."""
    now = _number(now, _MAX_EPOCH)
    updated = _number(_get(values, "updated"), _MAX_EPOCH)
    stale = _get(values, "stale") is True
    state, updated_label = _updated_label(updated, stale, now, tz)
    running = _count(_get(values, "lanes_running"))
    maximum = _count(_get(values, "lanes_max"))
    ready = _count(_get(values, "ready_count"))
    usage = _number(_get(values, "usage_pct"), 200)
    plan = _number(_get(values, "plan_pct"), 200)
    projected = _number(_get(values, "projected_pct"), 200)
    reset = _number(_get(values, "reset_at"), _MAX_EPOCH)
    return {
        "state": _clean(state),
        "updatedLabel": _clean(updated_label),
        "lanesRunning": _clean(_count_text(running)),
        "lanesMax": _clean(_count_text(maximum)),
        "readyLabel": _clean(f"hazır bekleyen {ready} dilim" if ready is not None else ""),
        "waiting": _clean(""),  # The board has no Salih-facing source (K41).
        "usagePct": min(usage, 100) if usage is not None else -1,
        "planPct": min(plan, 100) if plan is not None else -1,
        "limitPct": 95,
        "usageLabel": _clean(f"%{int(usage)}" if usage is not None else ""),
        "usageDetail": _clean(_usage_detail(plan, projected)),
        "resetLabel": _clean(_reset_label(reset, now, tz)),
        "todayCount": _clean(_count_text(_count(_get(values, "today_passed")))),
        "todayDetail": _clean(""),
        "lanes": _lanes(_get(values, "lanes"), now),
        "idleLabel": _clean(_idle_label(maximum, running, _get(values, "queue_head"))),
        "staleMark": _clean("pano eski" if updated is not None and now is not None
                            and now - updated > _STALE_AFTER else ""),
        "readError": _clean("pano okunamadı" if _get(values, "unreadable") is True else ""),
        "conveyorLabel": _clean(_conveyor_label(values)),
        "queue": _queue(_get(values, "queue_rows")),
        "plan": [],
        "summary": _clean(""),
    }


def _ctl_reason(reason):
    """FACECONVCTL1: a receipt reason as one short printable line."""
    if reason is None:  # a refusal without a reason reads plain "reddedildi"
        return ""
    return " ".join("".join(c if c.isprintable() else " " for c in str(reason)).split())[:60]


def _ctl_is(outcome, name):
    kind = getattr(conv_receipts, name, None)
    return outcome is kind or (isinstance(kind, type) and isinstance(outcome, kind))


def _ctl_status(outcome):
    """FACECONVCTL1: the word one request shows; only a receipt says applied or refused."""
    if _ctl_is(outcome, "Refused"):
        reason = _ctl_reason(getattr(outcome, "reason", ""))
        return f"reddedildi: {reason}" if reason else "reddedildi"
    if _ctl_is(outcome, "Applied"):
        return "uyguland\u0131"
    if _ctl_is(outcome, "Pending"):
        return "istendi"
    return "yan\u0131t yok"


def _no_controls():
    return {"controls": False, "paused": False, "lanesUp": -1, "lanesDown": -1,
            "controlStatus": "", "rowStatus": {}}


def _fresh(values, now):
    """BOARDVIEWFIX1: True only when the pane shows neither "Eski veri" nor "pano eski"."""
    now = _number(now, _MAX_EPOCH)
    updated = _number(_get(values, "updated"), _MAX_EPOCH)
    if now is None or updated is None:
        return False
    state, _ = _updated_label(updated, _get(values, "stale") is True, now, 180)
    return state == "ok" and now - updated <= _STALE_AFTER


def controls(values, now, requests=()):
    """FACECONVCTL1: the Konveyor control strip from the board values and this
    device's requests (each {id, action, slice, created}); the state comes from
    receipts only. Hidden when the board is unreadable; the buttons stay
    disabled while the board stamp is missing or stale; never raises."""
    try:
        if not hasattr(values, "get") or not values or values.get("unreadable"):
            return _no_controls()
        strip = _no_controls()
        strip["controls"] = _fresh(values, now)
        strip["paused"] = values.get("paused") is True
        lanes = values.get("lanes_max")
        if type(lanes) is int and 0 <= lanes <= port.LANES_MAX:
            strip["lanesUp"] = lanes + 1 if lanes < port.LANES_MAX else -1
            strip["lanesDown"] = lanes - 1 if lanes > 0 else -1
        found = conv_receipts.receipts(values.get("control_receipts"))
        rows = {}
        for request in requests or ():
            word = _ctl_status(found.lookup(request["id"], int(now), request["created"]))
            if request.get("slice"):
                rows[request["slice"]] = word
            else:
                strip["controlStatus"] = word
        strip["rowStatus"] = rows
        return strip
    except Exception:
        return _no_controls()
