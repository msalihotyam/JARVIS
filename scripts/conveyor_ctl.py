"""CONVCTLAPPLY1 (K49): the conveyor applies the window's control requests, one receipt each.

The service leaves requests in <root>/talk/state/conveyor_requests; this module only reads that
folder (never writes or deletes there), judges each file with conv_request.parse and applies or
refuses it. Consumed request ids (the file stem) and their receipts go in the conveyor's own
ledger build/conveyor/ctl_seen.jsonl; the board shows its last MAX_RECEIPTS. Authority never
moves here: key1, push, the breaker, model/tier and every pace cap except max_lanes are out of
reach (the action enum in conv_request is the whole surface). Nothing public raises.
"""
from __future__ import annotations

import json
import os
import re
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from jarvis import conv_request  # noqa: E402

MAX_PER_ROUND = conv_request.MAX_PENDING  # 32; the 33rd waits for the next round
MAX_SEEN = 2000
MAX_RECEIPTS = 20
MAX_LANES_CAP = 12  # conveyor.MAX_LANES_CAP
WINDOW = "pencere:"  # first word of a PAUSE the window wrote; resume removes only these
USAGE_STOP = 95
MAX_LEDGER_BYTES = 1 << 20  # the board reads the same tail (conveyor_board.CTL_TAIL_BYTES)
INTERRUPTED = "interrupted"  # receipt reason: an apply started but its receipt never landed
_TORN_ID = re.compile(rb'"id":"([0-9a-f]{32})"')
_TORN_ACT = re.compile(rb'"action":"([a-z_]{1,32})"')
_BOM = b"\xef\xbb\xbf"
_BIN = getattr(os, "O_BINARY", 0)


def _at(now):
    return datetime.fromtimestamp(now, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _put(path, data):
    """tmp + fsync + os.replace: a crash never leaves a torn file. Raises OSError (caller -> 'io')."""
    tmp = path.with_name(f".{path.name}.ctl.tmp")
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _rewrite(path, raw, obj):
    """Write obj as indented JSON keeping the file's BOM and line endings (CRLF stays CRLF)."""
    text = json.dumps(obj, indent=2, ensure_ascii=False) + "\n"
    if b"\r\n" in raw:
        text = text.replace("\n", "\r\n")
    _put(path, (_BOM if raw.startswith(_BOM) else b"") + text.encode("utf-8"))


def _pause_text(path):
    """None when there is no PAUSE, else its text ('' when unreadable: counts as not the window's)."""
    try:
        return path.read_bytes()[:256].decode("utf-8", "replace")
    except FileNotFoundError:
        return None
    except OSError:
        return ""


def _n6_stopped(root):
    """Mirror of n6_limited_run._stopped: a stop record holds until its root-cause note and go exist."""
    n6 = root / "build" / "n6"
    try:
        if not (n6 / "stop.json").exists():
            return False
        rec = json.loads((n6 / "stop.json").read_text(encoding="utf-8"))
        sid = rec.get("id") if isinstance(rec, dict) else None
        if not isinstance(sid, str) or not sid.strip():
            return True
        note = (n6 / "stop_rootcause.md").read_text(encoding="utf-8")
        go = (n6 / "stop_go").read_text(encoding="utf-8").strip()
        return not (sid in note and go == sid)
    except Exception:
        return True  # unreadable counts as STOP


def _gate(root, gates):
    """None when raising (resume, more lanes) is allowed, else the refusal reason. Fail-closed."""
    try:
        g = gates()
    except Exception:
        return "gate"
    if not isinstance(g, dict):
        return "gate"
    if g.get("breaker") is not False:
        return "breaker_open"
    if _n6_stopped(root):
        return "n6_stop"
    usage = g.get("usage")
    if g.get("usage_hold") is not False or (
            usage is not None and (type(usage) not in (int, float) or not usage < USAGE_STOP)):
        return "usage"
    if g.get("pace_closed") is not False:
        return "pace_closed"
    return None


def _apply(req, root, gates, queued, stop=None):
    """None (applied) or the refusal reason for one parsed request."""
    base = root / "build" / "conveyor"
    pause = base / "PAUSE"
    if req.action == "pause":  # reducing: always accepted
        try:
            fd = os.open(pause, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BIN)
        except FileExistsError:
            return None  # already paused (by anyone): the pause holds
        with os.fdopen(fd, "wb") as f:
            f.write(f"{WINDOW} {req.id}".encode("ascii"))
        return None
    if req.action == "resume":
        text = _pause_text(pause)
        if text is not None and not text.startswith(WINDOW):
            return "paused_by_other"
        why = _gate(root, gates)
        if why:
            return why
        if text is not None:
            # shortcut: the bot could write PAUSE between the read and this unlink; one-writer-per-round is fine for v1
            pause.unlink(missing_ok=True)
        return None
    if req.action == "set_lanes":
        path = base / "pace.json"
        try:
            raw = path.read_bytes()
            pace = json.loads(raw.decode("utf-8-sig"))
        except FileNotFoundError:
            return "no_pace"
        except ValueError:
            return "pace_unreadable"
        if not isinstance(pace, dict):
            return "pace_unreadable"
        target = max(1, min(req.n, MAX_LANES_CAP))  # n=0 is not "stop": pause is
        low = pace.get("min_lanes")  # hand-set; conveyor.load_pace refuses a file with min_lanes > max_lanes
        if type(low) in (int, float) and target < MAX_LANES_CAP and low >= target + 1:
            return "below_min_lanes"
        cur = pace.get("max_lanes")
        if not (type(cur) is int and target <= cur):  # raising (or unknown): gated
            text = _pause_text(pause)
            if text is not None and not text.startswith(WINDOW):
                return "paused_by_other"
            why = _gate(root, gates)
            if why:
                return why
        if cur != target:
            pace["max_lanes"] = target  # the only pace key reachable from the window (B1)
            _rewrite(path, raw, pace)
        return None
    if req.action == "stop_slice":  # reducing: no gate, no PAUSE check
        if stop is None:
            return "not_supported"
        try:
            why = stop(req.slice)
        except Exception:
            return "stop_failed"
        return why if why in (None, "not_running", "not_stoppable") else "stop_failed"
    path = base / "backlog.json"
    try:
        raw = path.read_bytes()
        blob = json.loads(raw.decode("utf-8-sig"))
    except FileNotFoundError:
        return "not_in_queue"
    except ValueError:
        return "backlog_unreadable"
    slices = blob.get("slices") if isinstance(blob, dict) else None
    if not isinstance(slices, list):
        return "backlog_unreadable"
    idx = next((i for i, s in enumerate(slices) if isinstance(s, dict) and s.get("id") == req.slice), None)
    if idx is None or not queued(req.slice):
        return "not_in_queue"
    s = slices[idx]
    if req.action == "hold_slice":
        changed = s.get("held") is not True
        s["held"] = True
    elif req.action == "release_slice":
        changed = s.pop("held", None) is not None
    else:
        j = idx - 1 if req.action == "prio_up" else idx + 1
        changed = 0 <= j < len(slices)  # at an edge: applied, nothing moves
        if changed:
            slices[idx], slices[j] = slices[j], slices[idx]
    if changed:
        _rewrite(path, raw, blob)
    return None


def _peek(raw):
    """The action word of a refused file, only when it is in the enum (else None: off the board)."""
    if len(raw) > conv_request.MAX_BYTES:
        return None  # oversize is refused whole: its first bytes are never parsed
    try:
        action = json.loads(raw.decode("utf-8")).get("action")
        return action if action in conv_request.ACTIONS else None
    except Exception:
        return None


def _read(folder, name):
    """(bytes, None) | (None, reason). A link, junction or hard link is refused before reading."""
    path = folder / name
    try:
        st = os.lstat(path)
        if conv_request._linked(st) or not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            return None, "link"
        fd = os.open(path, os.O_RDONLY | _BIN)
        with os.fdopen(fd, "rb") as f:
            fs = os.fstat(f.fileno())
            if (fs.st_ino, fs.st_dev) != (st.st_ino, st.st_dev) or fs.st_nlink > 1:
                return None, "link"  # swapped between lstat and open
            return f.read(conv_request.MAX_BYTES + 1), None
    except FileNotFoundError:
        return None, None  # pruned by the service meanwhile: nothing to receipt
    except OSError:
        return None, "unreadable"


def _scan(path):
    """(records, {torn id: action | None}, bad line count, ends with a newline) | None when unreadable or over the cap.

    A line that is not a JSON object with a str id (torn by a crash, bad UTF-8, hostile) is counted;
    any request id inside it still counts as seen, never as new. Its action word is kept only when the
    line names exactly one id and one action and no other torn line disagrees (else None).
    """
    try:
        fd = os.open(path, os.O_RDONLY | _BIN)
    except FileNotFoundError:
        return [], {}, 0, True
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as f:
            data = f.read(MAX_LEDGER_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_LEDGER_BYTES:
        return None  # nothing the conveyor writes gets this big: fail closed
    out, torn, bad = [], {}, 0
    for line in data.splitlines():
        try:
            rec = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            rec = None
        if isinstance(rec, dict) and isinstance(rec.get("id"), str):
            out.append(rec)
        elif line.strip():
            bad += 1
            ids = {m.decode("ascii") for m in _TORN_ID.findall(line)}
            words = set(_TORN_ACT.findall(line))
            act = words.pop().decode("ascii") if len(ids) == 1 and len(words) == 1 else None
            for i in ids:
                torn[i] = act if torn.get(i, act) == act else None
    return out, torn, bad, not data or data.endswith(b"\n")


def _ledger(path):
    """Ledger records, [] when absent; None when unreadable (then nothing is applied)."""
    scan = _scan(path)
    return None if scan is None else scan[0]


def tick(root, now, gates, *, queued=lambda sid: True, stop=None):
    """One round: apply at most MAX_PER_ROUND new requests; returns the receipts written. Never raises.

    gates() -> {"breaker", "usage", "usage_hold", "pace_closed"} is called only when a request would
    raise the pace (resume, more lanes); queued(sid) says whether a backlog slice is in the ready queue;
    stop(sid) -> None (stopped, requeued held) | "not_running" | "not_stoppable" | "stop_failed"
    (anything else or a raise: "stop_failed"). Without stop, stop_slice is "not_supported".
    """
    try:
        return _tick(Path(root), now, gates, queued, stop)
    except Exception:
        return []


def _tick(root, now, gates, queued, stop=None):
    folder = root / "talk" / "state" / conv_request.FOLDER
    try:
        if conv_request._linked(os.lstat(folder)):
            return []
        names = [(e.stat(follow_symlinks=False).st_mtime_ns, e.name) for e in os.scandir(folder)
                 if conv_request._NAME.fullmatch(e.name)]
    except OSError:
        return []  # no folder: nothing to do
    ledger = root / "build" / "conveyor" / "ctl_seen.jsonl"
    scan = _scan(ledger)
    if scan is None:
        return []
    seen, torn, _bad, clean = scan
    final = {r["id"] for r in seen if r.get("result") in ("applied", "refused")}
    acts = {r["id"]: r.get("action") for r in seen}
    # seen but never receipted: the apply may have run before a crash, so it never runs again
    pending = list(dict.fromkeys([r["id"] for r in seen if r["id"] not in final] + sorted(set(torn) - final)))
    done = set(acts) | set(torn)
    todo = sorted(n for n in names if n[1][:-5] not in done)[:MAX_PER_ROUND]
    if not todo and not pending:
        return []
    refused, parsed = [], []
    for mtime, name in todo:
        stem = name[:-5]
        raw, why = _read(folder, name)
        if raw is None:
            if why:
                refused.append((stem, None, why))
            continue
        req = conv_request.parse(raw, now)
        if isinstance(req, conv_request.Refused):
            refused.append((stem, _peek(raw), req.reason))
        elif req.id != stem:
            refused.append((stem, req.action, "id_mismatch"))
        else:
            parsed.append((req.created, mtime, name, req))
    out, wrote, lead = [], [], b"" if clean else b"\n"  # a torn tail never glues onto the next record
    ledger.parent.mkdir(parents=True, exist_ok=True)

    def put(rec):  # an OSError propagates: then nothing after it is applied
        nonlocal lead
        with open(ledger, "ab") as f:
            f.write(lead + (json.dumps(rec, separators=(",", ":")) + "\n").encode("utf-8"))
            f.flush()
            os.fsync(f.fileno())
        lead = b""
        wrote.append(rec)

    for stem in pending[:MAX_PER_ROUND]:
        action = next((a for a in (acts.get(stem), torn.get(stem))
                       if isinstance(a, str) and a in conv_request.ACTIONS), None)
        if action is None and conv_request._ID.fullmatch(stem):  # torn before its action: the request file
            raw, _why = _read(folder, stem + ".json")  # names it (id-shaped stem only: no path, no NUL)
            action = None if raw is None else _peek(raw)
        rec = {"id": stem, "action": action, "result": "refused", "reason": INTERRUPTED, "at": _at(now)}
        put(rec)
        out.append(rec)
    for stem, action, why in refused + [(r.id, r, None) for *_, r in sorted(parsed, key=lambda t: t[:3])]:
        if why is None:
            req, action = action, action.action
            put({"id": stem, "action": action, "result": "applying", "reason": None, "at": _at(now)})
            try:
                why = _apply(req, root, gates, queued, stop)
            except Exception:
                why = "io"
        rec = {"id": stem, "action": action, "result": "refused" if why else "applied", "reason": why,
               "at": _at(now)}
        put(rec)
        out.append(rec)
    seen += wrote
    if len(seen) > MAX_SEEN and len(pending) <= MAX_PER_ROUND:  # torn ids left unreceipted would be lost
        last = {r["id"]: i for i, r in enumerate(seen)}  # one record per id: its newest
        live = {n[:-5] for _, n in names}
        idx = sorted(last.values())
        hot = set([i for i in idx if seen[i]["id"] in live][-conv_request.MAX_PENDING:])
        keep = sorted(hot | set([i for i in idx if i not in hot][-MAX_SEEN:]))  # overflow live ids share MAX_SEEN
        _put(ledger, "".join(json.dumps(seen[i], separators=(",", ":")) + "\n" for i in keep).encode("utf-8"))
    return out


def receipts(root):
    """The board's control_receipts: the last MAX_RECEIPTS ledger records with an enum action. Never raises."""
    try:
        seen = _ledger(Path(root) / "build" / "conveyor" / "ctl_seen.jsonl") or []
        keys = ("id", "action", "result", "reason", "at")
        return [{k: r.get(k) for k in keys} for r in seen
                if r.get("action") in conv_request.ACTIONS and r.get("result") in ("applied", "refused")][-MAX_RECEIPTS:]
    except Exception:
        return []
