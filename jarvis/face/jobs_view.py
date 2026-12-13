"""Project the job registry's read model into display values for the PC panes."""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass

from jarvis.job_registry import DONE_LIMIT, Job, View

_STATE_TEXT = {
    "running": "sürüyor",
    "scheduled": "zamanlanmış",
    "stopping": "durduruluyor",
    "stopped": "durduruldu",
    "stop_failed": "durdurulamadı",
    "done": "bitti",
    "failed": "başarısız",
    "unknown_outcome": "Sonuç bilinmiyor",  # UNKVIS2R2: startup recovery could not tell how the turn ended
}
_REASON_LIMIT = 80
_WORD_LIMIT = 24  # FAILVIS1: longer than every failure word


@dataclass(frozen=True)
class Refused:
    reason: str


def _clean(text):
    return "".join(char for char in text if not unicodedata.category(char).startswith("C"))


def _state(job, fail_words):
    """FAILVIS1: a failed brain_turn row carries the caller's word; no map or a malformed word keeps today's text.

    The caller (the local service) owns the one word table; the port refuses any board state outside it."""
    if fail_words is None or job.state != "failed" or job.kind != "brain_turn":
        return _STATE_TEXT[job.state]
    word = fail_words.get(job.id)
    if type(word) is not str or not word.strip() or word != _clean(word) or len(word) > _WORD_LIMIT:
        return _STATE_TEXT["failed"]
    return _STATE_TEXT["failed"] + " · " + word


def _item(job, reasons, pane, fail_words=None):
    if type(job) is not Job:
        return None
    if (type(job.state) is not str or job.state not in _STATE_TEXT or type(job.id) is not str
            or type(job.kind) is not str or type(job.title) is not str or type(job.stoppable) is not bool
            or (job.parent is not None and type(job.parent) is not str)
            or (pane == "done" and type(job.ended) is not int)):
        return None
    item = {"id": job.id, "kind": job.kind, "title": _clean(job.title), "state": _state(job, fail_words),
            "stoppable": job.stoppable, "parent": job.parent}
    if job.state == "stop_failed":
        reason = reasons.get(job.id)
        if isinstance(reason, str):
            item["reason"] = _clean(reason)[:_REASON_LIMIT]
    return item


def build(view, stop_reasons=None, fail_words=None) -> dict | Refused:
    """Build the visible panes and count skipped items, or refuse a malformed view.

    fail_words (FAILVIS1): job id -> word for failed brain turns; None keeps the plain failed text, any
    non-dict counts as an empty map, and an absent or malformed word keeps the plain failed text."""
    if (type(view) is not View or type(view.scheduled_hidden) is not bool
            or type(view.running) is not tuple or type(view.done) is not tuple
            or (not view.scheduled_hidden and type(view.scheduled) is not tuple)):
        return Refused("invalid job view")

    reasons = stop_reasons if isinstance(stop_reasons, Mapping) else {}
    words = None if fail_words is None else fail_words if type(fail_words) is dict else {}
    panes = {"running": view.running, "done": view.done}
    if not view.scheduled_hidden:
        panes["scheduled"] = view.scheduled

    out = {"skipped": 0}
    for pane, jobs in panes.items():
        entries = []
        for job in jobs:
            item = _item(job, reasons, pane, words)
            if item is None:
                out["skipped"] += 1
                continue
            entries.append((job, item))
        if pane == "done":
            entries.sort(key=lambda entry: (-entry[0].ended, entry[0].id))
            entries = entries[:DONE_LIMIT]
        out[pane] = [item for _, item in entries]
    return out
