"""TGMODELLINE1: the short line that says which model and effort wrote an answer, such as "Opus 5.6 · yüksek".

Pure. Both values come from the record of that very answer; anything outside the closed lists gives "" (no line).
The model's name is the window's own (display_model_name); the effort words are the window header's (tested equal).
"""

import re

from jarvis.ui.present import display_model_name

#: the effort of a call -> its word; "" is a model without an effort setting, whose name stands alone as in the window
EFFORT_WORDS = {"low": "düşük", "medium": "orta", "high": "yüksek", "xhigh": "çok yüksek", "max": "en yüksek", "": ""}
_MODEL = re.compile(r"claude-(?:fable|opus|sonnet|haiku)-[0-9]{1,2}(?:-[0-9]{1,2})?(?:-[0-9]{8})?(?:\[1m\])?")


def sign(record):
    """The line for one answer's record (model id, effort), or "" when either is unknown. Never raises."""
    if type(record) is not tuple or len(record) != 2 or any(type(part) is not str for part in record):
        return ""
    model, effort = record
    if not _MODEL.fullmatch(model) or effort not in EFFORT_WORDS:
        return ""
    name, word = display_model_name(model), EFFORT_WORDS[effort]
    return f"{name} · {word}" if word else name
