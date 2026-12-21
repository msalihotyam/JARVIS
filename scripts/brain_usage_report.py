"""BRAINUSAGE1 F2: per-day summary of a brain usage file (jarvis/brain_usage.py writes it).

    python scripts/brain_usage_report.py <path to talk/state/brain_usage.jsonl>

Reads only the named file. Refuses a link or any non-regular file, a file over MAX_BYTES (checked before
reading), bytes that are not ASCII, and any line that is not exactly KEYS (or the older seven, twelve or sixteen keys,
whose missing timings read as -1, missing BRAINDIAG1 codes as rc -1, sub "none", turns -1, err "none" and missing
WARMTTL1 gap_s and warm as null) with int counts, a bool ok, the BRAINDIAG1 codes in range, gap_s null or an int
0..2**63-1 and warm null or a bool. A -1 (not reported) is left out of that column's statistics.

Per UTC day: asks, median and p90 (nearest rank) of in, cache_r share, median out, the median per-ask
quota weight; then (BRAINWARM1) a "<day> split" line with median and p90 of each cold-start timing in ms,
when that day has any; then (BRAINDIAG1) a "<day> failed" line with the count of each sub and err value
among the failed asks, when that day has any. Then (WARMTTL1), when any line has a gap_s, one "gap <bucket>"
line per bucket of the seconds since the previous turn (GAP_BUCKETS, plus "none" for null) with asks, cache_r share
and the median per-ask quota weight. Formula, in input-token equivalents, with the public API price
ratios as the estimate:
    weight = in + 1.25 * cache_w + 0.1 * cache_r + 5 * out
    cache_r share = sum(cache_r) / sum(in + cache_w + cache_r)
"""
import datetime
import json
import math
import os
import stat
import statistics
import sys

MAX_BYTES = 4_000_000  # twice the writer's 2 MB cap
MAX_COUNT = 2**63 - 1  # the writer writes -1 for anything larger
MAX_T = 253_402_300_799  # 9999-12-31T23:59:59Z, the last second datetime can name
EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
TIMING_KEYS = ("spawn_ms", "init_ms", "tool_ms", "first_out_ms", "total_ms")  # BRAINWARM1
OLD_KEYS = ("t", "in", "out", "cache_w", "cache_r", "packet_chars", "ok")  # BRAINUSAGE1 lines: timings read as -1
WARM_KEYS = (*OLD_KEYS[:-1], *TIMING_KEYS, "ok")  # BRAINWARM1 lines: the BRAINDIAG1 codes read as unknown
DIAG_KEYS = ("rc", "sub", "turns", "err")  # BRAINDIAG1
DIAG16_KEYS = (*WARM_KEYS, *DIAG_KEYS)  # BRAINDIAG1 lines: gap_s and warm read as null
KEYS = (*DIAG16_KEYS, "gap_s", "warm")  # WARMTTL1
NO_DIAG = {"rc": -1, "sub": "none", "turns": -1, "err": "none", "gap_s": None, "warm": None}
GAP_BUCKETS = (("<60s", 60), ("1-3min", 180), ("3-5min", 300), ("5-10min", 600), ("10-30min", 1800), (">30min", None))
SUB_WORDS = ("success", "error_max_turns", "error_max_budget_usd", "error_during_execution", "other", "none")
ERR_WORDS = ("false", "true", "other", "none")
MIN_RC = -(2**63)
MAX_TURNS = 10_000
FORMULA = "weight = in + 1.25*cache_w + 0.1*cache_r + 5*out (input-token equivalents)"


def load(path):
    """(rows, None) or (None, reason). Never raises."""
    try:
        st = os.lstat(path)
    except OSError as e:
        return None, f"cannot stat: {type(e).__name__}"
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None, "not a regular file (link or other)"
    if st.st_size > MAX_BYTES:
        return None, f"file is {st.st_size} bytes, over {MAX_BYTES}"
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except OSError as e:
        return None, f"cannot read: {type(e).__name__}"
    if len(data) > MAX_BYTES:
        return None, f"file grew over {MAX_BYTES} bytes"
    try:
        text = data.decode("ascii")
    except UnicodeDecodeError:
        return None, "not ASCII"
    rows = []
    for number, raw in enumerate(text.split("\n"), 1):
        if raw == "":
            continue
        try:
            row = json.loads(raw)
        except (ValueError, RecursionError):
            return None, f"line {number}: not JSON"
        if isinstance(row, dict) and tuple(row) in (OLD_KEYS, WARM_KEYS, DIAG16_KEYS):
            row = {k: row.get(k, NO_DIAG.get(k, -1)) for k in KEYS}
        if not isinstance(row, dict) or tuple(row) != KEYS:
            return None, f"line {number}: keys are not exactly {', '.join(KEYS)}"
        if any(type(row[k]) is not int or not -1 <= row[k] <= MAX_COUNT for k in WARM_KEYS[:-1]) or type(row["ok"]) is not bool:
            return None, f"line {number}: a count is not an int in -1..2**63-1 or ok is not a bool"
        if (type(row["rc"]) is not int or not MIN_RC <= row["rc"] <= MAX_COUNT
                or type(row["turns"]) is not int or not -1 <= row["turns"] <= MAX_TURNS
                or row["sub"] not in SUB_WORDS or row["err"] not in ERR_WORDS):
            return None, f"line {number}: rc, sub, turns or err is not one of the BRAINDIAG1 codes"
        gap = row["gap_s"]
        if not (gap is None or type(gap) is int and 0 <= gap <= MAX_COUNT) or not (row["warm"] is None or type(row["warm"]) is bool):
            return None, f"line {number}: gap_s is not null or an int in 0..2**63-1, or warm is not null or a bool"
        if row["t"] > MAX_T:
            return None, f"line {number}: t is after 9999-12-31"
        rows.append(row)
    return rows, None


def _p90(values):
    return sorted(values)[math.ceil(0.9 * len(values)) - 1]


def _num(value):
    return "-" if value is None else (f"{value:g}" if isinstance(value, float) else str(value))


def _share_weight(rows):
    """cache_r share and median weight over the rows whose four token counts are all known."""
    full = [r for r in rows if min(r["in"], r["out"], r["cache_w"], r["cache_r"]) >= 0]
    prompt = sum(r["in"] + r["cache_w"] + r["cache_r"] for r in full)
    share = round(sum(r["cache_r"] for r in full) / prompt, 3) if prompt else None
    weights = [r["in"] + 1.25 * r["cache_w"] + 0.1 * r["cache_r"] + 5 * r["out"] for r in full]
    return share, round(statistics.median(weights), 1) if weights else None


def by_gap(rows):
    """WARMTTL1: one line per gap bucket (every bucket, then "none"), only when any row has a gap_s."""
    if all(r["gap_s"] is None for r in rows):
        return []
    groups = {name: [] for name, _ in GAP_BUCKETS} | {"none": []}
    for r in rows:
        name = "none" if r["gap_s"] is None else next(n for n, top in GAP_BUCKETS if top is None or r["gap_s"] < top)
        groups[name].append(r)
    return [f"gap {name} asks={len(group)} cache_r_share={_num(share)} weight_median={_num(weight)}"
            for name, group in groups.items() for share, weight in [_share_weight(group)]]


def summarize(rows):
    """One text line per UTC day, oldest first."""
    days = {}
    for row in rows:
        # epoch + timedelta, not fromtimestamp: that one fails past the platform's gmtime limit (Windows ~year 3000)
        day = "unknown" if row["t"] < 0 else (EPOCH + datetime.timedelta(seconds=row["t"])).date().isoformat()
        days.setdefault(day, []).append(row)
    out = []
    for day in sorted(days):
        group = days[day]
        ins = [r["in"] for r in group if r["in"] >= 0]
        outs = [r["out"] for r in group if r["out"] >= 0]
        share, weight = _share_weight(group)
        out.append(f"{day} asks={len(group)} ok={sum(r['ok'] for r in group)}"
                   f" in_median={_num(statistics.median(ins) if ins else None)}"
                   f" in_p90={_num(_p90(ins) if ins else None)} cache_r_share={_num(share)}"
                   f" out_median={_num(statistics.median(outs) if outs else None)}"
                   f" weight_median={_num(weight)}")
        timed = {k: [r[k] for r in group if r[k] >= 0] for k in TIMING_KEYS}
        if any(timed.values()):  # BRAINWARM1: the cold-start split, only for a day that has a timing at all
            out.append(f"{day} split" + "".join(
                f" {k}_median={_num(statistics.median(v) if v else None)} {k}_p90={_num(_p90(v) if v else None)}"
                for k, v in timed.items()))
        failed = [r for r in group if not r["ok"]]
        if failed:  # BRAINDIAG1: why the failed asks failed, only for a day that has one
            out.append(f"{day} failed" + "".join(
                f" {key}_{word}={n}" for key, words in (("sub", SUB_WORDS), ("err", ERR_WORDS)) for word in words
                if (n := sum(r[key] == word for r in failed))))
    return out


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: brain_usage_report.py <brain_usage.jsonl>", file=sys.stderr)
        return 2
    rows, reason = load(argv[0])
    if rows is None:
        print(f"refused: {reason}", file=sys.stderr)
        return 1
    for text in summarize(rows) + by_gap(rows):
        print(text)
    print(FORMULA)
    return 0


if __name__ == "__main__":
    sys.exit(main())
