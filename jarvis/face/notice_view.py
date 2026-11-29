"""FACENOTICEVIEW1: one plain conversation row -> its display-ready notice (QML contract item 16) or None.

Pure: only the supplied row is read; nothing raises. The row is a plain dict with "entry_id" (str),
"failed" (True when its answer failed) and "phone_redacted" (True when its phone copy hid content).
No adapter on main sets the two flags yet, so a row without them gives no notice (never invented).
"""

_ERROR = {"kind": "error", "strong": "Cevap üretilemedi.", "text": "Sözün kayıtta duruyor, kaybolmadı.",
          "mono": "", "tail": ""}
_SECRET = {"kind": "secret", "strong": "", "text": "Telefona giden kopya: ",
           "mono": "[gizli içerik var; PC'de bak]", "tail": " · asıl metin yalnız burada.",
           "actionLabel": "", "actionId": ""}
# type(x), never isinstance(x): isinstance reads x.__class__, which a hostile object can forge or make raise


def _get(m, key):
    try:
        return dict.get(m, key)  # base method: a dict subclass cannot override the lookup
    except Exception:
        return None


def for_row(row, retry_available=False) -> dict | None:
    if not issubclass(type(row), dict):
        return None
    entry_id = _get(row, "entry_id")
    if type(entry_id) is not str or not entry_id:
        return None
    if _get(row, "failed") is True:
        retry = retry_available is True  # K8: only when a retry command exists
        return {**_ERROR, "actionLabel": "Yeniden dene" if retry else "",
                "actionId": "retry:" + entry_id if retry else ""}
    if _get(row, "phone_redacted") is True:
        return dict(_SECRET)
    return None
