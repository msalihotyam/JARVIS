#!/usr/bin/env python3
"""JARVIS conveyor board: build/conveyor state -> one small JSON doc for the Pano "Konveyör" tab.

    python3 scripts/conveyor_board.py <repo_root> [--now ISO] [--no-samples]   # board JSON on stdout
    python3 scripts/conveyor_board.py --check FILE                              # validate a board file (exit 1 + messages)

Read-only. Opens exactly these files and nothing else:
  build/conveyor/{status,lanes,backlog,pace}.json
  build/conveyor/events.jsonl            (last ~2000 lines only)
  build/locks/{pool,ui}.json             (optional)
  build/reports/<ID>.md                  (first line only, for a slice that has no lane record)
  build/pano/usage_samples.jsonl         (own usage history)
  build/bot/shadow.json                  (orchestrator bot, shadow mode; optional)
  %USERPROFILE%/.claude/projects/<JARVIS dirs>/**/*.jsonl  (lane transcripts, read-only, only files
                                         touched in the last 12 h; only the last tool name + a file
                                         basename and token counts leave, never message text)
Never opens pager.json, push.settings.json, lanes.settings.json or any other settings/secret file.
Fields are whitelisted and every free text is cleaned (paths, URLs, secret-looking tokens removed).

The only write: one usage sample per run appended to build/pano/usage_samples.jsonl (last 48 h kept;
a missing directory or a read-only file is fine). --no-samples or --now (replay/testing) skip it.

Times: the conveyor writes naive Windows local times (Europe/Istanbul = UTC+03:00, no DST); every
time in the board is ISO 8601 with +03:00. Python 3.11+, stdlib only.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import sys

TZ = dt.timezone(dt.timedelta(hours=3))
SCHEMA_VERSION = 1

DONE = frozenset({"PASS", "GREEN", "COMPLETE", "INTEGRATED", "DROPPED"})   # slice is done
PASSED = frozenset({"PASS", "GREEN", "COMPLETE", "INTEGRATED"})            # counted as "geçti" today
REPORT_DONE = frozenset({"PASS", "GREEN"})                                 # report first line STATUS:

EVENT_TAIL = 2000
ALIVE_S = 180                 # status.updated_at within 3 min of now -> alive
RATE_WINDOW_H = 3.0           # usage rate from the last ~3 h of samples
RATE_MIN_SPAN_H = 1.0         # ... and only when they span at least 1 h
SAMPLES_KEEP_H = 48
SAMPLES_MAX_BYTES = 1 << 20    # read cap for usage_samples.jsonl (48 h of samples is ~25 KB)
CTL_TAIL_BYTES = 1 << 20       # read cap for ctl_seen.jsonl (only the last 20 receipts are shown)
LEDGER_TAIL_BYTES = 65536      # read cap for ledger/slices.jsonl (only the last measured row is used)
RESET_WEEKDAY, RESET_HOUR = 3, 22   # Salih 2026-10-14: the weekly limit renews Thursday 22:00 (+03:00)

MAX_QUEUE, MAX_WAVES, MAX_EVENTS, MAX_ATTENTION, MAX_LANES, MAX_MEMBERS = 8, 6, 10, 10, 16, 40
SIZE_AIM, SIZE_CAP = 15_000, 40_000

ACTIVITIES = ("çalışıyor", "testte", "UI kilidi bekliyor", "boşta")
MEMBER_STATES = ("done", "running", "waiting", "blocked")
KIND = {"dispatch": "başladı", "finish": "bitti", "ci_result": "CI", "push": "push",
        "auto_fix": "düzeltme", "error": "hata"}
CI_TR = {"success": "yeşil", "failure": "kırmızı", "cancelled": "iptal", "timed_out": "zaman aşımı"}
READER_TR = {"needs_orchestrator": "orkestratör", "needs_salih": "Salih", "stalled": "takıldı",
             "pass": "geçti", "fail": "kaldı", "blocked": "takıldı"}
ID_RE = re.compile(r"^[A-Za-z0-9_.+-]{1,40}$")   # no ":" (F3: "D:x" is a drive-relative path)

# ---------------------------------------------------------------- small helpers

def num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    try:
        float(v)  # an int past float range (10**400) would raise OverflowError in later arithmetic
    except OverflowError:
        return None
    return v


def as_int(v):
    n = num(v)
    return int(round(n)) if n is not None else None


def as_str(v):
    return v if isinstance(v, str) and v else None


def as_list(v):
    return v if isinstance(v, list) else []


def as_dict(v):
    return v if isinstance(v, dict) else {}


_URL = re.compile(r"https?://\S+", re.I)
_WINPATH = re.compile(r"(?:\b[A-Za-z]:[\\/]|\\\\)[^\s'\"<>|,;)\]]*")
_BACKSLASH = re.compile(r"\S*\\\S*")
_POSIX = re.compile(r"(?<![\w.~-])/(?:home|Users|mnt|tmp|root|var|etc|opt|srv|private|run|media)/[^\s'\"<>|,;)\]]*")
_BEARER = re.compile(r"bearer\s+\S+", re.I)
_SECRET_WORD = re.compile(r"\S*(?:ntfy|sk-ant|api[_-]?key|apikey|bearer|password)\S*", re.I)
_LONG_RUN = re.compile(r"[A-Za-z0-9_-]{32,}")
_SECRET_CHECK = re.compile(r"ntfy|sk-ant|api_key|apikey|bearer|password", re.I)


def clean(v, cap):
    """Free text from the files -> short, single-line, no paths/URLs/secrets, at most `cap` chars."""
    if v is None:
        return None
    s = v if isinstance(v, str) else str(v)
    s = s.encode("utf-8", "replace").decode("utf-8")  # lone surrogates -> "?", else the final encode raises
    s = _URL.sub("…", s)
    s = _WINPATH.sub("…", s)
    s = _BACKSLASH.sub("…", s)
    s = _POSIX.sub("…", s)
    s = _BEARER.sub("[gizli]", s)
    s = _SECRET_WORD.sub("[gizli]", s)
    s = _LONG_RUN.sub(lambda m: m.group(0)[:8] + "…", s)
    s = re.sub(r"\s+", " ", s).strip()
    if len(s) > cap:
        s = s[: cap - 1].rstrip() + "…"
    return s or None


def clean_id(v):
    s = as_str(v)
    if s is None:
        return None
    s = s.strip()
    # F2: an id check()'s secret walk would reject goes through clean() too, so build() never blanks the board
    if ID_RE.match(s) and not _SECRET_CHECK.search(s) and not _LONG_RUN.search(s):
        return s
    return clean(s, 40)


def parse_time(v):
    """ISO string (naive = local +03:00) or epoch seconds -> aware datetime in TZ."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        try:
            return dt.datetime.fromtimestamp(float(v), TZ)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(v, str) or not v.strip():
        return None
    try:
        d = dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=TZ)
        return d.astimezone(TZ)  # OverflowError past year 1..9999 after the shift
    except (ValueError, OverflowError):
        return None


def iso(d):
    return d.astimezone(TZ).isoformat(timespec="seconds") if d else None


def load_json(path):
    try:
        with open(path, encoding="utf-8-sig") as fh:
            return json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None


def _tail_bytes(path, cap):
    """Last <= cap bytes of an appended file, partial first line dropped; b"" on any OS error."""
    try:
        with open(path, "rb") as fh:
            start = max(0, fh.seek(0, 2) - cap)   # tail only
            fh.seek(max(0, start - 1))
            cut = start > 0 and fh.read(1) != b"\n"   # the tail starts mid-line
            data = fh.read(cap)   # bounded even if the file grows after the seek
    except OSError:
        return b""
    if cut:
        data = data[data.find(b"\n") + 1:] if b"\n" in data else b""   # drop the partial first line
    return data


def tail_lines(path, n):
    """Last n lines of a text file without reading the whole file."""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            pos = fh.tell()
            buf = b""
            while pos > 0 and buf.count(b"\n") <= n and len(buf) < 16_000_000:
                step = min(65536, pos)
                pos -= step
                fh.seek(pos)
                buf = fh.read(step) + buf
    except OSError:
        return []
    lines = buf.split(b"\n")
    if pos > 0:
        lines = lines[1:]          # first line may be cut
    return [ln.decode("utf-8", "replace") for ln in lines[-n:] if ln.strip()]


def report_status(root, sid):
    """First line of build/reports/<ID>.md -> 'PASS' / 'GREEN' / ... or None (missing = not done)."""
    if not isinstance(sid, str) or not ID_RE.match(sid) or sid in (".", ".."):
        return None
    try:
        with open(os.path.join(root, "build", "reports", sid + ".md"), encoding="utf-8", errors="replace") as fh:
            first = fh.readline(512)
    except OSError:
        return None
    first = first.lstrip("﻿").strip()
    if not first.startswith("STATUS:"):
        return None
    rest = first.split(":", 1)[1].split()
    return rest[0].strip(".,;").upper() if rest else None


def norm_file(f):
    return f.replace("\\", "/").strip().lstrip("./").rstrip("/") if isinstance(f, str) else ""


def files_overlap(a, b):
    for x in a:
        if not x or x == "@none":
            continue
        for y in b:
            if not y or y == "@none":
                continue
            if x == y:
                return True
            if x.startswith("@") or y.startswith("@"):
                continue
            if x.startswith(y + "/") or y.startswith(x + "/"):
                return True
    return False


def next_reset(now):
    days = (RESET_WEEKDAY - now.weekday()) % 7
    cand = (now + dt.timedelta(days=days)).replace(hour=RESET_HOUR, minute=0, second=0, microsecond=0)
    if cand <= now:
        cand += dt.timedelta(days=7)
    return cand


def err_short(msg):
    s = clean(msg, 200) or ""
    head = s.split(":", 1)[0].strip()
    m = re.search(r"\b([A-Z][A-Za-z]*(?:Error|Exception|Expired)|WinError \d+|rc=\S+|timed out)", s)
    parts = [head[:32]] if head else []
    if m and m.group(1) not in head:
        parts.append(m.group(1))
    return clean(" · ".join(parts), 60) or "hata"


def attention_reason(reason):
    s = clean(reason, 400) or ""
    m = re.match(r"^STATUS (\w+); reader (\w+): (.*)$", s)
    if m:
        status, kind, rest = m.group(1), m.group(2), m.group(3)
        rest = re.sub(r"^Lane " + re.escape(status) + r":\s*", "", rest)
        s = f"{status} · {READER_TR.get(kind, kind)}: {rest}"
    return clean(s, 120) or "–"


def band_tr(st):
    pace = as_dict(st.get("pace"))
    b = str(pace.get("band") or "").strip().lower()
    if st.get("paused") is True:
        return "duraklatıldı"
    if st.get("breaker") == "open":
        return "sigorta açık"
    if st.get("usage_hold") is True:
        return "kota bekletiyor"
    if st.get("memory_hold") is True or b == "memory hold":
        return "bellek bekletiyor"
    if st.get("disk_hold") is True or b == "disk hold":
        return "disk bekletiyor"
    if pace.get("mode") == "full_burn" or b == "full_burn":
        return "tam hız"
    if b.startswith("paced: ahead"):
        return "kota önde · yavaş"
    return "normal"

# ---------------------------------------------------------------- the board

_CTL_ACTIONS = ("pause", "resume", "set_lanes", "hold_slice", "release_slice", "stop_slice",
                "prio_up", "prio_down")  # jarvis.conv_request.ACTIONS; the board stays stdlib-only


def _ctl_receipts(root):
    """CONVCTLAPPLY1: the last 20 window control receipts from conveyor_ctl's ledger; [] on any error."""
    try:
        lines = _tail_bytes(os.path.join(root, "build", "conveyor", "ctl_seen.jsonl"),
                            CTL_TAIL_BYTES).decode("utf-8", "replace").splitlines()
        out = []
        for line in lines:
            try:
                r = json.loads(line)
            except (ValueError, RecursionError):   # one hostile line must not blank every receipt
                continue
            if (isinstance(r, dict) and isinstance(r.get("id"), str) and r.get("action") in _CTL_ACTIONS
                    and r.get("result") in ("applied", "refused")):
                out.append({k: r.get(k) for k in ("id", "action", "result", "reason", "at")})
        return out[-20:]
    except Exception:
        return []


def build(root, now, write_samples=True):
    B = os.path.join(root, "build")
    status = as_dict(load_json(os.path.join(B, "conveyor", "status.json")))
    lanes_raw = load_json(os.path.join(B, "conveyor", "lanes.json"))
    lanes_raw = lanes_raw if isinstance(lanes_raw, dict) else {}
    lanes = {k: v for k, v in lanes_raw.items() if isinstance(k, str) and isinstance(v, dict)}
    backlog = as_dict(load_json(os.path.join(B, "conveyor", "backlog.json")))
    slices = [s for s in as_list(backlog.get("slices")) if isinstance(s, dict) and as_str(s.get("id"))]
    meta = {s["id"]: s for s in slices}
    pace_cfg = as_dict(load_json(os.path.join(B, "conveyor", "pace.json")))
    pool = load_json(os.path.join(B, "locks", "pool.json"))
    ui = as_dict(load_json(os.path.join(B, "locks", "ui.json")))
    events = []
    for line in tail_lines(os.path.join(B, "conveyor", "events.jsonl"), EVENT_TAIL):
        try:
            e = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(e, dict) and isinstance(e.get("event"), str):
            events.append(e)

    sb = {}   # status.json backlog states: the conveyor's own view (fallback only)
    for b in as_list(status.get("backlog")):
        if isinstance(b, dict) and as_str(b.get("id")):
            sb[b["id"]] = b.get("state")

    done_cache = {}

    def is_done(sid):
        if sid in done_cache:
            return done_cache[sid]
        rec = lanes.get(sid)
        if rec is not None:
            r = as_str(rec.get("status")) in DONE   # as_str: a list/dict status is unhashable
        else:
            r = report_status(root, sid) in REPORT_DONE or as_str(sb.get(sid)) in DONE
        done_cache[sid] = r
        return r

    def running(sid):
        rec = lanes.get(sid)
        return rec is not None and not rec.get("finished")

    def member_state(sid):
        if is_done(sid):
            return "done"
        rec = lanes.get(sid)
        if rec is not None:
            return "running" if not rec.get("finished") else "blocked"
        return "blocked" if sb.get(sid) == "BLOCKED" else "waiting"

    # ---- conveyor
    seen = parse_time(status.get("updated_at"))
    alive = bool(seen) and abs((now - seen).total_seconds()) <= ALIVE_S
    pace_st = as_dict(status.get("pace"))
    err = status.get("last_error") or pace_st.get("error")
    if isinstance(err, dict):
        try:
            err = err.get("message") or json.dumps(err, ensure_ascii=False)
        except (ValueError, RecursionError):
            err = "hata okunamadı"
    conveyor = {
        "alive": alive,
        "paused": status.get("paused") is True,
        "error": clean(err, 100) if err else (None if status else "status.json okunamadı"),
        "band": band_tr(status) if status else "–",
        "lanes_max": as_int(pace_st.get("max_lanes")) if as_int(pace_st.get("max_lanes")) is not None else as_int(pace_cfg.get("max_lanes")),
        "lanes_min": as_int(pace_cfg.get("min_lanes")),
        "seen": iso(seen),
    }

    # ---- usage
    pct = num(status.get("usage_pct"))
    if pct is None:
        pct = num(pace_st.get("usage_pct"))
    reset = next_reset(now)
    hours_to_reset = round((reset - now).total_seconds() / 3600, 1)
    samples_path = os.path.join(B, "pano", "usage_samples.jsonl")
    own = []
    for line in _tail_bytes(samples_path, SAMPLES_MAX_BYTES).splitlines():
        try:
            o = json.loads(line.decode("utf-8"))   # undecodable bytes drop this line only
        except (ValueError, RecursionError):
            continue
        t, p = parse_time(as_dict(o).get("t")), num(as_dict(o).get("pct"))
        if t and p is not None:
            own.append((t, p))
    pts = list(own)
    for e in events:
        if e.get("event") == "pace" and num(e.get("usage_pct")) is not None:
            t = parse_time(e.get("ts"))
            if t:
                pts.append((t, num(e["usage_pct"])))
    if seen and pct is not None:
        pts.append((seen, pct))
    win = sorted({(t, p) for t, p in pts if now - dt.timedelta(hours=RATE_WINDOW_H) <= t <= now + dt.timedelta(minutes=5)})
    for i in range(len(win) - 1, 0, -1):     # a quota reset inside the window: keep only what follows it
        if win[i][1] < win[i - 1][1] - 2:
            win = win[i:]
            break
    rate = None
    if len(win) >= 2:
        span_h = (win[-1][0] - win[0][0]).total_seconds() / 3600
        if span_h >= RATE_MIN_SPAN_H:
            r = max(0.0, (float(win[-1][1]) - float(win[0][1])) / span_h)   # int - int can leave float range
            rate = round(r, 2) if math.isfinite(r) else None   # huge finite samples can overflow to inf
    projected = None
    if rate is not None and pct is not None:
        proj = pct + rate * hours_to_reset
        projected = round(proj) if math.isfinite(proj) else None
    # Ajan Ofisi (Salih 2026-10-30, "kota daha doğru"): when the % was measured, from which lane family, and where
    # the pace plan says it should be now (latest pace event's pace_line). Read-only, usage fields only.
    meas_at, meas_src = None, None
    ledger = _tail_bytes(os.path.join(B, "ledger", "slices.jsonl"), LEDGER_TAIL_BYTES)
    for line in reversed(ledger.decode("utf-8", "replace").splitlines()):
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(row, dict) and isinstance(as_dict(row.get("seven_day")).get("end"), (int, float)):
            meas_at, meas_src = parse_time(row.get("end")), "hat bitişi"
            break
    for fam in ("opus", "sonnet", "haiku", "fable"):
        d = load_json(os.path.join(B, "lanes", fam + ".json"))
        if isinstance(d, dict) and isinstance(d.get("seven_pct"), (int, float)):
            t = parse_time(d.get("updated_at"))
            if t and (meas_at is None or t > meas_at):
                meas_at, meas_src = t, fam
    plan_pct = None   # conveyor.py pace_line: 100 * (now - window_start) / (days * 24 h), paced mode only
    try:
        if pace_cfg.get("mode") == "paced" and num(pace_cfg.get("days")):
            ws = parse_time(pace_cfg.get("window_start"))
            if ws:
                plan_pct = round(min(100.0, max(0.0, 100 * (now - ws).total_seconds() / 86400 / num(pace_cfg["days"]))), 1)
    except (TypeError, ValueError, OverflowError):
        plan_pct = None
    usage = {
        "pct": pct,
        "measured_at": iso(meas_at) if meas_at else None,
        "measured_by": meas_src,
        "plan_pct": plan_pct,
        "reset_at": iso(reset),
        "hours_to_reset": hours_to_reset,
        "rate_pct_per_h": rate,
        "projected_pct_at_reset": min(projected, 999) if projected is not None else None,
    }
    if write_samples and pct is not None:
        _write_sample(samples_path, now, pct, own)

    # ---- memory / tests
    mem = as_dict(status.get("memory"))
    memory = {
        "free_gb": num(mem.get("free_gb")),
        "commit_pct": num(mem.get("commit_pct")),
        "hold": status.get("memory_hold") is True,
        "limit_commit_pct": num(pace_cfg.get("max_commit_pct")),
        "min_free_gb": num(pace_cfg.get("min_free_mem_gb")),
        "seen": iso(seen) if seen else None,
    }
    pool_tokens = {}
    if isinstance(pool, dict):
        for k, v in pool.items():
            n = as_int(v)
            if n and n > 0:
                pool_tokens[str(k)] = n
    ui_lane = clean_id(ui.get("lane"))
    tests = {
        "pool_used": sum(pool_tokens.values()) if isinstance(pool, dict) else None,
        "pool_total": as_int(pace_cfg.get("test_pool_tokens")),
        "ui_lock": ui_lane,
    }
    lane_pid = {}
    if ui_lane and ui.get("pid") is not None:
        lane_pid[ui_lane] = str(ui.get("pid"))
    for lid, rec in lanes.items():
        if as_int(rec.get("pid")) is not None:
            lane_pid.setdefault(lid, str(as_int(rec.get("pid"))))

    # ---- titles for lanes the backlog does not know (auto-fix / rerun lanes)
    extra_title = {}
    for e in events:
        if e.get("event") == "auto_fix" and as_str(e.get("lane")):
            base = e["lane"]
            if as_str(e.get("fix")):
                extra_title[e["fix"]] = f"{base}: otomatik düzeltme"
            if as_str(e.get("rerun")):
                extra_title[e["rerun"]] = f"{base}: yeniden koşu"

    def title_of(sid):
        m = meta.get(sid)
        t = clean(m["title"], 120) if m and as_str(m.get("title")) else None
        if t:   # a blank title falls back to the id
            return t
        if sid in extra_title:
            return clean(extra_title[sid], 120)
        mm = re.match(r"^(INT\w*?)-AFX$", sid)
        if mm:
            return f"{mm.group(1)}: otomatik düzeltme"
        mm = re.match(r"^(INT\w*?)-R\d*$", sid)
        if mm:
            return f"{mm.group(1)}: yeniden koşu"
        return clean(sid, 120)

    open_ints = [s["id"] for s in slices if s["id"].upper().startswith("INT") and not is_done(s["id"])
                 and not (lanes.get(s["id"]) or {}).get("finished")]

    def wave_of(sid):
        m = meta.get(sid) or {}
        if as_str(m.get("wave")):
            return clean_id(m["wave"])
        for w in open_ints:
            if sid in as_list((meta.get(w) or {}).get("depends_on")):
                return clean_id(w)
        return None

    # ---- running lanes, in start order
    run = []
    for lid, rec in lanes.items():
        if rec.get("finished"):
            continue
        started = parse_time(rec.get("started_at")) or parse_time(rec.get("started_ts"))
        run.append((started or now, lid, rec, started))
    run.sort(key=lambda x: (x[0], x[1]))
    lanes_out, running_files = [], {}
    for _, lid, rec, started in run:
        if not (clean_id(lid) and title_of(lid)):   # F4: a blank lane key would blank the whole board in check()
            continue
        m = meta.get(lid) or {}
        if lid == ui_lane:
            activity = "testte"
        elif lane_pid.get(lid) and pool_tokens.get(lane_pid[lid]):
            activity = "testte"
        elif rec.get("idle") is True:
            activity = "boşta"
        else:
            activity = "çalışıyor"
        files = [norm_file(f) for f in as_list(rec.get("files") or m.get("files")) if isinstance(f, str)]
        running_files[lid] = files
        lanes_out.append({
            "id": clean_id(lid),
            "title": title_of(lid),
            "model": clean(rec.get("model") or m.get("model"), 20),
            "effort": clean(rec.get("effort") or m.get("effort"), 20),
            "tier": clean(m.get("tier"), 8),
            "wave": wave_of(lid),
            "started": iso(started),
            "activity": activity,
        })

    # ---- queue: the next approved, not-done, not-started slices (ready ones first: that is the dispatch order)
    ready, waiting = [], []
    for s in slices:
        sid = s["id"]
        if s.get("approved") is not True or sid in lanes or is_done(sid) or not (clean_id(sid) and title_of(sid)):
            continue
        deps = [d for d in as_list(s.get("depends_on")) if isinstance(d, str)]
        open_deps = [d for d in deps if not is_done(d)]
        item = {"id": clean_id(sid), "title": title_of(sid), "model": clean(s.get("model"), 20),
                "effort": clean(s.get("effort"), 20), "tier": clean(s.get("tier"), 8)}
        if open_deps:
            shown = [c for c in (clean_id(d) for d in open_deps[:3]) if c]   # a blank id is dropped, counted in +N
            extra = len(open_deps) - len(shown)
            item.update(state="waiting", wait_on=shown, conflict=None,
                        why=clean("bekliyor: " + ", ".join(shown) + (f" +{extra}" if extra else ""), 120))
            waiting.append(item)
        else:
            mine = [norm_file(f) for f in as_list(s.get("files")) if isinstance(f, str)]
            conflict = next((lid for lid, fl in running_files.items() if files_overlap(mine, fl)), None)
            parts = ["sırada"]
            if memory["hold"]:
                parts.append("bellek bekliyor")
            if status.get("usage_hold") is True:
                parts.append("kota bekliyor")
            if conflict:
                parts.append(f"dosya çakışması: {conflict}")
            item.update(state="ready", wait_on=[], conflict=clean_id(conflict) if conflict else None,
                        why=clean(" · ".join(parts), 120))
            ready.append(item)
        if len(ready) >= MAX_QUEUE:
            break
    queue = (ready + waiting)[:MAX_QUEUE]

    # ---- waves: INT slices still to integrate (finished-but-blocked INT lanes are terminal; attention/auto-fix own them)
    waves = []
    for s in slices:
        sid = s["id"]
        if not sid.upper().startswith("INT") or s.get("approved") is not True or is_done(sid):
            continue
        rec = lanes.get(sid)
        if rec is not None and rec.get("finished"):
            continue
        members, all_done = [], True
        for d in as_list(s.get("depends_on")):
            if not isinstance(d, str) or d.upper().startswith("INT"):
                continue
            all_done = all_done and is_done(d)   # every member counts, blank or past the display cap too
            cid = clean_id(d)
            if cid and cid not in [m["id"] for m in members]:   # a blank id is not drawn
                members.append({"id": cid, "state": member_state(d)})
        members = members[:MAX_MEMBERS]
        n_done = sum(1 for m in members if m["state"] == "done")
        waves.append({"id": clean_id(sid), "running": running(sid), "members": members,
                      "done": n_done, "total": len(members), "ready": all_done})
        if len(waves) >= MAX_WAVES:
            break

    # ---- attention (the conveyor already hides ack'ed items)
    attention = []
    for a in as_list(status.get("attention"))[:MAX_ATTENTION]:
        if not isinstance(a, dict) or not (as_str(a.get("id")) or as_str(a.get("reason"))):
            continue
        attention.append({"id": clean_id(a.get("id")) or "–", "reason": attention_reason(a.get("reason")),
                          "since": iso(parse_time(a.get("since")))})

    # ---- notable events, newest first
    evs = []
    for e in reversed(events):
        kind = e.get("event")
        if kind not in KIND:
            continue
        lane = clean_id(e.get("lane"))
        if kind == "dispatch":
            st = clean(" · ".join(x for x in (as_str(e.get("model")), as_str(e.get("effort"))) if x), 40)
        elif kind == "finish":
            st = clean(e.get("status"), 24)
        elif kind == "ci_result":
            r = as_str(e.get("result"))
            st = CI_TR.get(r, clean(r, 24)) if r else None
        elif kind == "push":
            sha = as_str(e.get("sha"))
            st = sha[:7] if sha and re.fullmatch(r"[0-9a-fA-F]{7,64}", sha) else None
            if not lane:
                m = re.match(r"^push-[0-9a-fA-F]{7,64}-([A-Za-z0-9_-]{1,24})$", as_str(e.get("approval")) or "")
                lane = m.group(1).upper() if m else None
        elif kind == "auto_fix":
            st = clean_id(e.get("fix"))
        else:
            st = err_short(e.get("message"))
        t = parse_time(e.get("ts"))
        evs.append({"time": iso(t), "lane": lane, "kind": KIND[kind], "status": st})
        if len(evs) >= MAX_EVENTS:
            break

    # ---- today (lane records finished since 00:00 local)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    fin = passed = 0
    for rec in lanes.values():
        if not rec.get("finished"):
            continue
        t = parse_time(rec.get("finished_ts"))
        if t and midnight <= t <= now + dt.timedelta(minutes=5):
            fin += 1
            if as_str(rec.get("status")) in PASSED:
                passed += 1

    board = {
        "v": SCHEMA_VERSION,
        "updated": iso(now),
        "conveyor": conveyor,
        "usage": usage,
        "memory": memory,
        "tests": tests,
        "lanes": lanes_out[:MAX_LANES],
        "queue": queue,
        "waves": waves,
        "attention": attention,
        "events": evs,
        "today": {"finished": fin, "passed": passed},
        "control_receipts": _ctl_receipts(root),
    }
    # keep it small: trim the long lists if ever needed
    while len(dumps(board).encode("utf-8")) > SIZE_CAP:
        for key in ("events", "waves", "queue", "attention"):
            if len(board[key]) > 1:
                board[key] = board[key][:-1]
                break
        else:
            for w in board["waves"]:
                w["members"] = w["members"][: max(1, len(w["members"]) // 2)]
            if all(len(w["members"]) <= 1 for w in board["waves"]):
                break
    return board


def _write_sample(path, now, pct, own):
    """Append one usage sample (last 48 h kept). Any OSError (missing dir, read-only) is ignored."""
    try:
        if os.path.exists(path) and (not os.access(path, os.W_OK) or not os.stat(path).st_mode & 0o222):
            return   # read-only on purpose (also honoured when running as root)
        keep_from = now - dt.timedelta(hours=SAMPLES_KEEP_H)
        line = json.dumps({"t": iso(now), "pct": pct}) + "\n"
        if own and min(t for t, _ in own) < keep_from:
            kept = [(t, p) for t, p in own if t >= keep_from]
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                for t, p in kept:
                    fh.write(json.dumps({"t": iso(t), "pct": p}) + "\n")
                fh.write(line)
            os.replace(tmp, path)
        else:
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
    except OSError:
        pass


def dumps(board):
    return json.dumps(board, ensure_ascii=False, separators=(",", ":"))

# ---------------------------------------------------------------- --check

def check(board):
    errs = []

    def want(cond, msg):
        if not cond:
            errs.append(msg)

    def is_iso(v):
        return isinstance(v, str) and v.endswith("+03:00") and parse_time(v) is not None

    def opt(v, kinds):
        return v is None or (isinstance(v, kinds) and not isinstance(v, bool))

    def opt_s(v, cap):
        return v is None or (isinstance(v, str) and len(v) <= cap)

    def s(v, cap):
        return isinstance(v, str) and 0 < len(v) <= cap

    if not isinstance(board, dict):
        return ["board is not a JSON object"]
    for k, kind in (("updated", str), ("conveyor", dict), ("usage", dict), ("memory", dict), ("tests", dict),
                    ("lanes", list), ("queue", list), ("waves", list), ("attention", list), ("events", list),
                    ("today", dict)):
        want(isinstance(board.get(k), kind), f"{k}: missing or not {kind.__name__}")
    if errs:
        return errs
    j = board.get("jarvis")
    if j is not None:
        want(isinstance(j, dict) and isinstance(j.get("open_ok"), bool) and isinstance(j.get("use_ok"), bool)
             and isinstance(j.get("why"), str) and len(j.get("why")) <= 160 and not (j.get("use_ok") and not j.get("open_ok")),
             "jarvis: needs bool open_ok/use_ok, why <= 160, and use_ok implies open_ok")
    want(is_iso(board["updated"]), "updated: not ISO 8601 with +03:00")
    b = board.get("bot")
    if b is not None:
        ok = (isinstance(b, dict) and b.get("mode") == "gölge" and isinstance(b.get("alive"), bool)
              and (b.get("updated") is None or is_iso(b.get("updated")))
              and isinstance(b.get("today"), int) and isinstance(b.get("acts_today"), int)
              and isinstance(b.get("decisions"), list) and len(b["decisions"]) <= BOT_KEEP)
        want(ok, "bot: bad shape")
        for i, d in enumerate(b.get("decisions") if ok else []):
            want(isinstance(d, dict) and d.get("do") in BOT_DO.values()
                 and (d.get("time") is None or is_iso(d.get("time")))
                 and opt_s(d.get("rule"), 20) and opt_s(d.get("target"), 60) and opt_s(d.get("saw"), 120),
                 f"bot.decisions[{i}]: bad item")
        gr = b.get("grad") if isinstance(b, dict) else None
        want(gr is None or (isinstance(gr, dict) and isinstance(gr.get("ready"), bool)
                            and all(opt(gr.get(k), (int, float)) and gr.get(k) is not None for k in ("days", "pushes", "agree_pct"))),
             "bot.grad: bad shape")

    c = board["conveyor"]
    want(isinstance(c.get("alive"), bool), "conveyor.alive: not bool")
    want(isinstance(c.get("paused"), bool), "conveyor.paused: not bool")
    want(opt_s(c.get("error"), 120), "conveyor.error: not a short string or null")
    want(s(c.get("band"), 40), "conveyor.band: missing or > 40 chars")
    want(opt(c.get("lanes_max"), int), "conveyor.lanes_max: not int/null")
    want(opt(c.get("lanes_min"), int), "conveyor.lanes_min: not int/null")
    want(c.get("seen") is None or is_iso(c.get("seen")), "conveyor.seen: not ISO +03:00/null")

    u = board["usage"]
    want(opt(u.get("pct"), (int, float)), "usage.pct: not number/null")
    want(is_iso(u.get("reset_at")), "usage.reset_at: not ISO +03:00")
    rd = parse_time(u.get("reset_at")) if isinstance(u.get("reset_at"), str) else None
    want(rd is None or (rd.weekday() == RESET_WEEKDAY and rd.hour == RESET_HOUR and rd.minute == 0),
         "usage.reset_at: not a Thursday 22:00")
    for k in ("hours_to_reset", "rate_pct_per_h", "projected_pct_at_reset"):
        want(opt(u.get(k), (int, float)), f"usage.{k}: not number/null")
    want(u.get("rate_pct_per_h") is not None or u.get("projected_pct_at_reset") is None,
         "usage.projected_pct_at_reset set without a rate")

    m = board["memory"]
    for k in ("free_gb", "commit_pct", "limit_commit_pct", "min_free_gb"):
        want(opt(m.get(k), (int, float)), f"memory.{k}: not number/null")
    want(isinstance(m.get("hold"), bool), "memory.hold: not bool")

    t = board["tests"]
    want(opt(t.get("pool_used"), int), "tests.pool_used: not int/null")
    want(opt(t.get("pool_total"), int), "tests.pool_total: not int/null")
    want(opt_s(t.get("ui_lock"), 40), "tests.ui_lock: not a lane id/null")

    def cap_list(key, n):
        want(len(board[key]) <= n, f"{key}: more than {n} items")
        for i, x in enumerate(board[key]):
            if not isinstance(x, dict):
                errs.append(f"{key}[{i}]: not an object")
        return [x for x in board[key] if isinstance(x, dict)]

    for i, l in enumerate(cap_list("lanes", MAX_LANES)):
        p = f"lanes[{i}]"
        want(s(l.get("id"), 40), f"{p}.id")
        want(s(l.get("title"), 140), f"{p}.title: missing or > 140")
        for k, n in (("model", 20), ("effort", 20), ("tier", 8), ("wave", 40)):
            want(opt_s(l.get(k), n), f"{p}.{k}")
        want(l.get("started") is None or is_iso(l.get("started")), f"{p}.started: not ISO +03:00")
        want(l.get("activity") in ACTIVITIES, f"{p}.activity: not one of {ACTIVITIES}")
        want(opt_s(l.get("doing"), 60), f"{p}.doing")
        want(l.get("doing_at") is None or is_iso(l.get("doing_at")), f"{p}.doing_at: not ISO +03:00")
        tk = l.get("tokens")
        want(tk is None or (isinstance(tk, dict) and set(tk) == {"out", "total", "tools"}
                            and all(isinstance(tk[k], int) and tk[k] >= 0 for k in tk)), f"{p}.tokens")
    for i, q in enumerate(cap_list("queue", MAX_QUEUE)):
        p = f"queue[{i}]"
        want(s(q.get("id"), 40), f"{p}.id")
        want(s(q.get("title"), 140), f"{p}.title")
        want(s(q.get("why"), 120), f"{p}.why: missing or > 120")
        want(q.get("state") in (None, "ready", "waiting"), f"{p}.state")
        want(isinstance(q.get("wait_on", []), list) and len(q.get("wait_on", [])) <= 3, f"{p}.wait_on")
    for i, w in enumerate(cap_list("waves", MAX_WAVES)):
        p = f"waves[{i}]"
        want(s(w.get("id"), 40), f"{p}.id")
        ms = w.get("members")
        want(isinstance(ms, list) and len(ms) <= MAX_MEMBERS, f"{p}.members: not a list <= {MAX_MEMBERS}")
        for j, mm in enumerate(ms if isinstance(ms, list) else []):
            want(isinstance(mm, dict) and s(mm.get("id"), 40) and mm.get("state") in MEMBER_STATES,
                 f"{p}.members[{j}]: needs id + state in {MEMBER_STATES}")
        want(isinstance(w.get("done"), int) and isinstance(w.get("total"), int)
             and not isinstance(w.get("done"), bool) and 0 <= w.get("done", -1) <= w.get("total", -1),
             f"{p}.done/total")
        want(isinstance(w.get("ready"), bool), f"{p}.ready: not bool")
    for i, a in enumerate(cap_list("attention", MAX_ATTENTION)):
        want(s(a.get("id"), 40) and s(a.get("reason"), 120), f"attention[{i}]: needs id and reason <= 120")
    for i, e in enumerate(cap_list("events", MAX_EVENTS)):
        p = f"events[{i}]"
        want(e.get("time") is None or is_iso(e.get("time")), f"{p}.time")
        want(opt_s(e.get("lane"), 40), f"{p}.lane")
        want(e.get("kind") in KIND.values(), f"{p}.kind: not one of {tuple(KIND.values())}")
        want(opt_s(e.get("status"), 60), f"{p}.status")
    td = board["today"]
    want(isinstance(td.get("finished"), int) and isinstance(td.get("passed"), int)
         and 0 <= td.get("passed", -1) <= td.get("finished", -1), "today.finished/passed")

    # secret guard over every key and string
    def walk(v, path):
        if isinstance(v, dict):
            for k, x in v.items():
                walk(k, path + "{key}")
                walk(x, f"{path}.{k}")
        elif isinstance(v, list):
            for i, x in enumerate(v):
                walk(x, f"{path}[{i}]")
        elif isinstance(v, str):
            if _SECRET_CHECK.search(v):
                errs.append(f"secret guard: {path} contains a forbidden word")
            if _LONG_RUN.search(v) and not (re.fullmatch(r"board\.control_receipts\[\d+\]\.id", path)
                                            and re.fullmatch(r"[0-9a-f]{32}", v)):  # CONVCTLAPPLY1: request ids
                errs.append(f"secret guard: {path} has a 32+ char token-like run")
    walk(board, "board")

    size = len(dumps(board).encode("utf-8"))
    want(size <= SIZE_CAP, f"size {size} B > hard cap {SIZE_CAP} B")
    return errs

# ---------------------------------------------------------------- lane live (Ajan Ofisi)

LIVE_PREFIX = "c--dev-jarvis"   # same dirs as build/conveyor/usage_ledger.py
LIVE_MAX_AGE_S = 12 * 3600
LIVE_TAIL_BYTES = 400_000
_LANE_TAG = re.compile(r"@jarvis\s+lane=([A-Za-z0-9_-]+)")
_TOK_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")
_BASENAME_OK = re.compile(r"^[A-Za-z0-9_.\-]{1,48}$")


def _live_projects():
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, ".claude", "projects")


def _base(p):
    b = re.split(r"[\\/]", str(p or ""))[-1]
    return b if _BASENAME_OK.match(b) else None


def _doing_of(name, inp):
    """Last tool call -> short Turkish phrase. Only a tool name and a file basename ever leave."""
    inp = inp if isinstance(inp, dict) else {}
    f = _base(inp.get("file_path") or inp.get("notebook_path") or inp.get("path"))
    if name == "Read":
        return "okuyor" + (f": {f}" if f else "")
    if name in ("Edit", "MultiEdit", "NotebookEdit"):
        return "düzenliyor" + (f": {f}" if f else "")
    if name == "Write":
        return "yazıyor" + (f": {f}" if f else "")
    if name in ("Grep", "Glob"):
        return "kodda arıyor"
    if name in ("Bash", "PowerShell"):
        c = str(inp.get("command") or "")
        if re.search(r"test_parallel|pytest|unittest", c):
            return "test koşuyor"
        if re.search(r"\bruff\b", c):
            return "stil denetimi (ruff)"
        m = re.search(r"\bgit\s+(?:-\S+\s+)*([a-z][a-z-]{1,20})", c)
        if m:
            return "git " + m.group(1)
        if re.search(r"\bcodex\b", c):
            return "Codex'i çalıştırıyor"
        return "komut çalıştırıyor"
    if name in ("Task", "Agent"):
        return "alt ajana iş verdi"
    if name in ("TodoWrite", "TaskCreate", "TaskUpdate"):
        return "plan güncelliyor"
    if name in ("WebFetch", "WebSearch"):
        return "web'e bakıyor"
    n = re.sub(r"[^A-Za-z0-9_]", "", str(name or ""))[:20]
    return ("araç: " + n) if n else None


def _head_info(path):
    """(sessionId, lane tag) from the first lines of a transcript."""
    sid = lane = None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for i, line in enumerate(fh):
                if i > 60 or (sid and lane):
                    break
                try:
                    d = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(d, dict):
                    continue
                sid = sid or d.get("sessionId")
                m = d.get("message")
                if lane is None and d.get("type") == "user" and isinstance(m, dict):
                    c = m.get("content")
                    txt = c if isinstance(c, str) else " ".join(
                        b.get("text", "") for b in c if isinstance(b, dict)) if isinstance(c, list) else ""
                    t = _LANE_TAG.search(txt[:300])
                    if t:
                        lane = t.group(1)
    except OSError:
        return None, None
    return sid, lane


def lane_live(board, now):
    """Adds doing / doing_at / tokens to running lanes from their Claude Code transcripts (read-only)."""
    lanes = [l for l in board.get("lanes", []) if isinstance(l, dict) and l.get("id")]
    if not lanes:
        return
    root = _live_projects()
    if not os.path.isdir(root):
        return
    cutoff = now.timestamp() - LIVE_MAX_AGE_S
    files = []
    for d in os.listdir(root):
        full = os.path.join(root, d)
        if not (d.lower().startswith(LIVE_PREFIX) and os.path.isdir(full)):
            continue
        for dp, _dn, fn in os.walk(full):
            for f in fn:
                if f.endswith(".jsonl"):
                    p = os.path.join(dp, f)
                    try:
                        mt = os.path.getmtime(p)
                    except OSError:
                        continue
                    if mt >= cutoff:
                        files.append((mt, p))
    heads = {p: (mt,) + _head_info(p) for mt, p in files}
    lane_sids = {}
    for p, (mt, sid, lane) in heads.items():
        if lane and sid:
            lane_sids.setdefault(lane, set()).add(sid)
    for l in lanes:
        sids = lane_sids.get(l["id"])
        if not sids:
            continue
        started = parse_time(l.get("started"))
        msgs, tools, main = {}, 0, None
        for p, (mt, sid, _lane) in heads.items():
            if sid not in sids:
                continue
            is_sub = "subagents" in re.split(r"[\\/]", p)
            if not is_sub and (main is None or mt > main[0]):
                main = (mt, p)
            try:
                fh = open(p, encoding="utf-8", errors="replace")
            except OSError:
                continue
            with fh:
                for line in fh:
                    try:
                        d = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(d, dict) or d.get("type") != "assistant":
                        continue
                    ts = parse_time(d.get("timestamp"))
                    if started and ts and ts < started - dt.timedelta(minutes=2):
                        continue
                    m = d.get("message")
                    if not isinstance(m, dict):
                        continue
                    for b in m.get("content") or []:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            tools += 1
                    u = m.get("usage")
                    if isinstance(u, dict):
                        row = {k: max(0, as_int(u.get(k)) or 0) for k in _TOK_FIELDS}   # F2: check() rejects < 0
                        mid = m.get("id") or d.get("uuid")
                        old = msgs.get(mid)
                        if old is None or row["output_tokens"] >= old["output_tokens"]:
                            msgs[mid] = row
        if msgs:
            out = sum(r["output_tokens"] for r in msgs.values())
            tot = sum(sum(r.values()) for r in msgs.values())
            l["tokens"] = {"out": out, "total": tot, "tools": tools}
        if main:
            doing = at = None
            tail = _tail_bytes(main[1], LIVE_TAIL_BYTES).decode("utf-8", errors="replace").splitlines()
            for line in reversed(tail):
                try:
                    d = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if not isinstance(d, dict) or d.get("type") != "assistant":
                    continue
                m = d.get("message")
                blocks = m.get("content") if isinstance(m, dict) else None
                uses = [b for b in blocks or [] if isinstance(b, dict) and b.get("type") == "tool_use"]
                if uses:
                    doing = _doing_of(uses[-1].get("name"), uses[-1].get("input"))
                elif any(isinstance(b, dict) and b.get("type") == "text" for b in blocks or []):
                    doing = "yazıyor / düşünüyor"
                else:
                    continue
                at = parse_time(d.get("timestamp"))
                break
            if doing:
                l["doing"] = clean(doing, 60)
                l["doing_at"] = iso(at) if at else None


# ---------------------------------------------------------------- main

_SHA40 = re.compile(r"[0-9a-f]{40}")


def _git_ref(root, name):
    """A ref's sha from the main checkout's own .git files (no git process, no network); None on any doubt."""
    g = os.path.join(root, ".git")
    if not os.path.isdir(g):
        return None
    try:
        p = os.path.join(g, *name.split("/"))
        if os.path.isfile(p):
            with open(p, encoding="utf-8") as fh:
                v = fh.read().strip()
            return v if _SHA40.fullmatch(v) else None
        with open(os.path.join(g, "packed-refs"), encoding="utf-8") as fh:
            for line in fh:
                parts = line.strip().split(" ")
                if len(parts) == 2 and parts[1] == name and _SHA40.fullmatch(parts[0]):
                    return parts[0]
    except OSError:
        return None
    return None


def jarvis_state(root, board):
    """Salih 2026-10-14 16:17: may JARVIS be opened / used right now? Fail closed on any doubt.
    open_ok: no lane works in the main checkout ('@main-checkout', the INT lanes) and none is about to start there.
    use_ok: open_ok and local main == origin main (every pick verified by CI and pushed)."""
    slices = [x for x in as_list(as_dict(load_json(os.path.join(root, "build", "conveyor", "backlog.json"))).get("slices"))
              if isinstance(x, dict) and isinstance(x.get("id"), str)]
    by_id = {x["id"]: x for x in slices}
    lanes = as_dict(load_json(os.path.join(root, "build", "conveyor", "lanes.json")))

    def main_checkout(i):
        return "@main-checkout" in as_list((by_id.get(i) or {}).get("files"))

    def done(i):
        v = lanes.get(i)
        st = v.get("status") if isinstance(v, dict) else None
        if st:
            return st in ("PASS", "GREEN", "COMPLETE", "INTEGRATED", "DROPPED") or (
                i.startswith("INT") and not i.endswith("-R") and done(i + "-R"))
        return report_status(root, i) in ("PASS", "GREEN")

    running = [str(x.get("id")) for x in as_list(board.get("lanes")) if isinstance(x, dict)]
    busy = [i for i in running if main_checkout(i)]
    soon = [i for i, x in by_id.items()
            if main_checkout(i) and x.get("approved") is True and i not in lanes and not done(i)
            and all(done(d) or d in running for d in as_list(x.get("depends_on")) if isinstance(d, str))]
    local, origin = _git_ref(root, "refs/heads/main"), _git_ref(root, "refs/remotes/origin/main")
    verified = bool(local and origin and local == origin)
    open_ok = not busy and not soon
    use_ok = open_ok and verified
    if busy:
        why = f"{', '.join(busy[:2])} ana klasörde çalışıyor."
    elif soon:
        why = f"{', '.join(soon[:2])} yakında ana klasörde başlayacak."
    elif not (local and origin):
        why = "main durumu okunamadı."
    elif not verified:
        pend = [i for i, v in lanes.items() if i.startswith("INT") and isinstance(v, dict) and v.get("status") == "CI_PENDING"]
        why = (f"{pend[-1]}: GitHub testleri bekleniyor; main ({local[:7]}) henüz gönderilmedi." if pend else
               f"Yerel main ({local[:7]}) GitHub'dakinden ({origin[:7]}) farklı: testleri henüz geçmedi.")
    else:
        why = f"Ana klasörde iş yok; main GitHub ile aynı ({local[:7]})."
    return {"open_ok": open_ok, "use_ok": use_ok, "why": clean(why, 160),
            "main_local": local[:7] if local else None, "main_origin": origin[:7] if origin else None}


BOT_DO = {"none": "bir şey yapmazdı", "ack": "görüldü işareti koyardı", "rerun_ci_once": "CI'ı bir kez tekrarlatırdı",
          "write_key1": "key 1 verirdi", "ask_salih_key1": "Salih'ten key 1 isterdi",
          "queue_fix_slice": "düzeltme işi eklerdi", "hold_dispatch": "yeni işi durdururdu",
          "escalate_orchestrator": "orkestratöre sorardı", "page_salih": "Salih'e bildirirdi"}
BOT_KEEP, BOT_ALIVE_S = 6, 15 * 60


def bot_state(root, now):
    """Orchestrator bot (shadow mode) for the pano 'Bot' section: what it WOULD do, never acts.
    None when build/bot/shadow.json is missing; fail closed on any doubt (alive False, no rows)."""
    path = os.path.join(root, "build", "bot", "shadow.json")
    if not os.path.exists(path):
        return None
    sh = as_dict(load_json(path))
    try:
        mt = dt.datetime.fromtimestamp(os.path.getmtime(path), TZ).replace(microsecond=0)
    except OSError:
        mt = None
    rows, today = [], {}
    midnight = now.replace(hour=0, minute=0, second=0)
    for d in as_list(sh.get("decisions")):
        if not isinstance(d, dict) or d.get("would_do") not in BOT_DO:
            continue
        t = parse_time(d.get("ts"))
        if t and midnight <= t <= now + dt.timedelta(minutes=5):
            today[d["would_do"]] = today.get(d["would_do"], 0) + 1
        rows.append({"time": iso(t) if t else None, "do": BOT_DO[d["would_do"]],
                     "rule": clean(d.get("rule"), 20) or None, "target": clean(d.get("target"), 60) or None,
                     "saw": clean(d.get("saw"), 120) or None})
    out = {"mode": "gölge", "alive": bool(mt and (now - mt).total_seconds() <= BOT_ALIVE_S),
           "updated": iso(mt) if mt else None, "today": sum(today.values()),
           "acts_today": sum(v for k, v in today.items() if k != "none"),
           "decisions": rows[-BOT_KEEP:][::-1], "grad": None}
    g = as_dict(as_dict(sh.get("agreement")).get("graduation"))
    if g and all(num(g.get(k)) for k in ("days", "pushes", "agree_pct")) and isinstance(g.get("ready"), bool):
        out["grad"] = {"days": g["days"], "pushes": g["pushes"], "agree_pct": g["agree_pct"], "ready": g["ready"]}
    return out


def main(argv=None):
    try:
        return _main(argv)
    except Exception as e:  # F1 backstop: a typed refusal, never a traceback or a partial board
        print(f"BOARD BUILD FAILED (nothing printed): {type(e).__name__}", file=sys.stderr)
        return 1


def _main(argv):
    ap = argparse.ArgumentParser(description="JARVIS conveyor board for the Pano 'Konveyör' tab (read-only).")
    ap.add_argument("repo_root", nargs="?", help="JARVIS checkout (the folder that holds build/)")
    ap.add_argument("--check", metavar="FILE", help="validate a board file and exit")
    ap.add_argument("--now", help="reference time, ISO (naive = +03:00); replay/testing, implies --no-samples")
    ap.add_argument("--no-samples", action="store_true", help="do not append to build/pano/usage_samples.jsonl")
    args = ap.parse_args(argv)

    if args.check:
        try:
            with open(args.check, encoding="utf-8-sig") as fh:
                board = json.load(fh)
        except (OSError, ValueError, RecursionError) as e:
            print(f"BOARD CHECK FAILED: cannot read {args.check}: {e.__class__.__name__}", file=sys.stderr)
            return 1
        errs = check(board)
        if errs:
            print("BOARD CHECK FAILED:\n- " + "\n- ".join(errs), file=sys.stderr)
            return 1
        size = len(dumps(board).encode("utf-8"))
        note = "" if size <= SIZE_AIM else f" (over the {SIZE_AIM} B aim)"
        print(f"BOARD OK: {size} B{note}, {len(board['lanes'])} lanes, {len(board['queue'])} queued, "
              f"{len(board['waves'])} waves, {len(board['attention'])} attention, {len(board['events'])} events")
        return 0

    if not args.repo_root:
        ap.error("repo_root is required (or use --check FILE)")
    if args.now:
        now = parse_time(args.now)
        if now is None:
            ap.error("--now: not an ISO time")
    else:
        now = dt.datetime.now(TZ).replace(microsecond=0)
    board = build(args.repo_root, now, write_samples=not (args.no_samples or args.now))
    try:
        board["jarvis"] = jarvis_state(args.repo_root, board)
    except Exception as e:  # never let the board fail on this: fail closed instead
        board["jarvis"] = {"open_ok": False, "use_ok": False, "why": f"durum hesaplanamadı ({type(e).__name__}).",
                           "main_local": None, "main_origin": None}
    if not args.now:
        try:
            lane_live(board, now)
        except Exception:  # the live view never breaks the board: drop what it added
            for l in board.get("lanes", []):
                for k in ("doing", "doing_at", "tokens"):
                    l.pop(k, None)
    try:
        bot = bot_state(args.repo_root, now)
    except Exception:  # the bot section never breaks the board: leave it out
        bot = None
    if bot is not None:
        board["bot"] = bot
    errs = check(board)
    if errs:
        print("BOARD CHECK FAILED (nothing printed):\n- " + "\n- ".join(errs), file=sys.stderr)
        return 1
    sys.stdout.buffer.write(dumps(board).encode("utf-8") + b"\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
