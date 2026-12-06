"""Plain board values for the conveyor pane, read through the board reader only."""
from jarvis.face import board

# Board fields that already hold board_view's units (counts, 0-200 percentages) and pass through unchanged.
_SAME = ("lanes_running", "lanes_max", "today_passed", "usage_pct", "plan_pct", "projected_pct")


def _epoch(stamp):
    try:
        seconds = stamp.timestamp()
    except Exception:
        return None
    return seconds if type(seconds) is float else None


def _known(item, keys):
    return {key: value for key in keys if (value := getattr(item, key, None)) is not None}


def _lane(lane):
    row = _known(lane, ("id", "title", "doing", "model", "effort"))
    since = _epoch(getattr(lane, "started", None))
    if since is not None:
        row["since"] = since
    return row


def _queued(item):
    row = _known(item, ("title", "state", "why", "id"))
    waits = getattr(item, "wait_on", None)
    if type(waits) is tuple:
        row["wait_on"] = [name for name in waits if name is not None]
    return row


def values(found) -> dict:
    """Map a board.Board onto board_view's input keys; a field the board does not know is left out."""
    try:
        out = {key: getattr(found, key) for key in _SAME if getattr(found, key, None) is not None}
        for key in ("reset_at", "updated"):
            seconds = _epoch(getattr(found, key, None))
            if seconds is not None:
                out[key] = seconds
        stale = getattr(found, "stale", None)
        if type(stale) is bool:
            out["stale"] = stale
        lanes = getattr(found, "lanes", None)
        if type(lanes) is tuple:
            out["lanes"] = [_lane(lane) for lane in lanes]
        queue = getattr(found, "queue_head", None)
        if type(queue) is tuple:
            out["queue_head"] = list(queue)  # unknown titles stay as None so positions keep their order
        rows = getattr(found, "queue", None)
        if type(rows) is tuple:
            out["queue_rows"] = [_queued(row) for row in rows]
        for key, kind in (("paused", bool), ("alive", bool), ("band", str), ("error", str)):
            value = getattr(found, key, None)
            if type(value) is kind:
                out[key] = value
        receipts = getattr(found, "control_receipts", None)
        if type(receipts) is tuple:  # emitted only when the board carries the list
            out["control_receipts"] = [dict(item) for item in receipts]
        return out
    except Exception:
        return {}


def loader(path, clock, *, pano_dir=board.PANO_DIR):
    """Return a no-argument callable that reads the board file at path with a fresh clock() time on each call.

    A read without an updated time after a good read returns the last good values marked unreadable.
    """
    last = {}

    def load() -> dict:
        try:
            now = clock()
        except Exception:
            now = None  # the reader marks an unknown time as stale
        found = values(board.read(path, now, pano_dir=pano_dir))
        if "updated" in found:
            last.clear()
            last.update(found)
            return found
        return {**last, "unreadable": True} if last else found
    return load
