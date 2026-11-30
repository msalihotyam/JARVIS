"""FACECARDVIEW1: one approval card record -> the display-ready card (QML contract item 15).

The record is the port view model's approval_card Row, used as it is: card_id, text (-> body) and
buttons (non-empty = still pending). Pure and decides nothing: attributes are read by name, a missing
or wrong-typed one is unknown, a field with no source on the Row (title, expiry, outcome) stays empty
(K3). Nothing raises: an unusable card id gives None.
"""

LOCK_NOTE = "Bu onay yalnız Predator'daki pencereden verilir."
# Display words for every card class name on main (a test keeps the two in sync).
_PLAN_NAMES = ("scope", "priority", "plan", "lane_count", "pause_resume", "design_choice")
_SECURITY_NAMES = ("protected_file_key", "permission_profile", "allowlist", "destination_list",
                   "irreversible_deletion", "reset_right")
CLASS_LABELS = {**dict.fromkeys(_PLAN_NAMES, "Plan"), **dict.fromkeys(_SECURITY_NAMES, "Güvenlik")}


def _get(card, name):
    try:
        return getattr(card, name, None)
    except Exception:  # noqa: BLE001 - a hostile property is just an unknown field
        return None


def to_face(card, local, now=None, tz=180):
    """now/tz are kept for the caller's contract; the Row carries no time this view could use."""
    try:
        card_id = _get(card, "card_id")
        if type(card_id) is not str or not card_id:
            return None
        local = local is True
        buttons = _get(card, "buttons")
        waiting = type(buttons) is tuple and len(buttons) > 0
        text, kind = _get(card, "text"), _get(card, "card_class")
        return {
            "cardId": card_id,
            "title": "",
            "body": text[:2000] if type(text) is str else "",
            "classLabel": CLASS_LABELS.get(kind, "") if type(kind) is str else "",
            "waiting": waiting,
            "leftLabel": "",
            "canDecide": waiting and local,
            "lockNote": LOCK_NOTE if waiting and not local else "",
            "basisAvailable": False,  # K7
            "resultLabel": "",
        }
    except Exception:  # noqa: BLE001 - fail closed, RecursionError included
        return None
