"""FACECARDVIEW1: one approval card record -> the display-ready card (QML contract item 15).

Pure and decides nothing: attributes are read by name, a missing or wrong-typed one is unknown,
a field with no source stays empty (K3). No clock is read here; now and tz come from the caller.
Nothing raises: an unusable card id gives None.
"""
from jarvis.face.timefmt import clock, left

_MAX_TS = 4102444800  # same bound as timefmt: anything outside is an unknown time
CLASS_LABELS = {"plan": "Plan", "security": "Güvenlik", "send_message": "Mesaj"}
LOCK_NOTE = "Bu onay yalnız Predator'daki pencereden verilir."
EXPIRED_LABEL = "Süresi doldu, ret sayıldı"
RESULT_LABELS = {"APPROVED": "Onaylandı", "REJECTED": "Reddedildi", "EXPIRED": EXPIRED_LABEL}


def _get(card, name):
    try:
        return getattr(card, name, None)
    except Exception:  # noqa: BLE001 - a hostile property is just an unknown field
        return None


def _str(value, limit: int) -> str:
    return value[:limit] if type(value) is str else ""


def _time(value):
    """The value when it is a real finite int/float in 0 .. _MAX_TS (bool excluded), else None."""
    if type(value) is not int and type(value) is not float:
        return None
    return value if 0 <= value <= _MAX_TS else None  # NaN fails both comparisons


def to_face(card, local, now, tz=180):
    try:
        card_id = _get(card, "card_id")
        if type(card_id) is not str or not card_id:
            return None
        local = local is True
        status = _get(card, "status")
        status = status if type(status) is str else ""
        expiry, now = _time(_get(card, "expires_at")), _time(now)
        if expiry is None:
            live = True
        else:
            live = now is not None and expiry > now  # unknown now with a known expiry: not waiting
        waiting = status == "PENDING" and live
        result = ""
        if not waiting:
            if status == "PENDING" and expiry is not None and now is not None:
                result = EXPIRED_LABEL
            else:
                result = RESULT_LABELS.get(status, "")
            at = clock(_time(_get(card, "decided_at")), tz)
            if result and at:
                result += " · " + at
        kind = _get(card, "action_class")
        return {
            "cardId": card_id,
            "title": _str(_get(card, "title"), 200),
            "body": _str(_get(card, "body"), 2000),
            "classLabel": CLASS_LABELS.get(kind, "") if type(kind) is str else "",
            "waiting": waiting,
            "leftLabel": left(expiry, now) if waiting and expiry is not None else "",
            "canDecide": waiting and local,
            "lockNote": LOCK_NOTE if waiting and not local else "",
            "basisAvailable": False,  # K7
            "resultLabel": result,
        }
    except Exception:  # noqa: BLE001 - fail closed, RecursionError included
        return None
