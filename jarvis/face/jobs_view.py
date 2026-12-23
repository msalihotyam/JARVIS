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
    "queued": "sırada",  # AC2VIEW1
}
_REASON_LIMIT = 80
QUEUED_LIMIT = 200  # AC2VIEW1: waiting rows shown, port.JOB_RUNNING_CAP; the rest count as skipped


@dataclass(frozen=True)
class Refused:
    reason: str


def _clean(text):
    return "".join(char for char in text if not unicodedata.category(char).startswith("C"))


def _item(job, reasons, pane):
    if type(job) is not Job:
        return None
    if (type(job.state) is not str or job.state not in _STATE_TEXT or type(job.id) is not str
            or type(job.kind) is not str or type(job.title) is not str or type(job.stoppable) is not bool
            or (job.parent is not None and type(job.parent) is not str)
            or (pane == "done" and type(job.ended) is not int)
            or (job.state == "queued") != (pane == "queued")):  # AC2VIEW1: a waiting job shows only as waiting
        return None
    item = {"id": job.id, "kind": job.kind, "title": _clean(job.title), "state": _STATE_TEXT[job.state],
            "stoppable": job.stoppable, "parent": job.parent}
    if job.state == "stop_failed":
        reason = reasons.get(job.id)
        if isinstance(reason, str):
            item["reason"] = _clean(reason)[:_REASON_LIMIT]
    return item


def build(view, stop_reasons=None) -> dict | Refused:
    """Build the visible panes and count skipped items, or refuse a malformed view."""
    if (type(view) is not View or type(view.scheduled_hidden) is not bool
            or type(view.running) is not tuple or type(view.done) is not tuple or type(view.queued) is not tuple
            or (not view.scheduled_hidden and type(view.scheduled) is not tuple)):
        return Refused("invalid job view")

    reasons = stop_reasons if isinstance(stop_reasons, Mapping) else {}
    panes = {"running": view.running, "done": view.done}
    if not view.scheduled_hidden:
        panes["scheduled"] = view.scheduled
    if view.queued:  # AC2VIEW1: no waiting job keeps the old value
        panes["queued"] = view.queued

    out = {"skipped": 0}
    for pane, jobs in panes.items():
        entries = []
        for job in jobs:
            item = _item(job, reasons, pane)
            if item is None:
                out["skipped"] += 1
                continue
            entries.append((job, item))
        if pane == "done":
            entries.sort(key=lambda entry: (-entry[0].ended, entry[0].id))
            entries = entries[:DONE_LIMIT]
        elif pane == "queued":
            out["skipped"] += len(entries[QUEUED_LIMIT:])
            entries = entries[:QUEUED_LIMIT]
        out[pane] = [item for _, item in entries]
    return out
