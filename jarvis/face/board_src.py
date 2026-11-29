"""Plain board values for the conveyor pane, read through the board reader only."""
from jarvis.face import board

# Board fields that already hold board_view's units (counts, 0-200 percentages) and pass through unchanged.
_SAME = ("lanes_running", "lanes_max", "waiting_for_salih", "today_passed", "usage_pct", "plan_pct", "projected_pct")


def _epoch(stamp):
    try:
        seconds = stamp.timestamp()
    except Exception:
        return None
    return seconds if type(seconds) is float else None


def _lane(lane):
    row = {}
    for key in ("id", "doing"):
        value = getattr(lane, key, None)
        if value is not None:
            row[key] = value
    return row  # board.Lane has no start time, so "since" stays out.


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
        return out
    except Exception:
        return {}


def loader(path, clock, *, pano_dir=board.PANO_DIR):
    """Return a no-argument callable that reads the board file at path with a fresh clock() time on each call."""
    def load() -> dict:
        try:
            now = clock()
        except Exception:
            now = None  # the reader marks an unknown time as stale
        return values(board.read(path, now, pano_dir=pano_dir))
    return load
