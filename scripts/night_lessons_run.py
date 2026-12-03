"""NIGHTRUN1: one night of lessons (scripts/night_lessons.py) with the real broker, once per UTC date.

python scripts/night_lessons_run.py [--dry]

Reads build/reports/ of the main checkout, writes build/orch/lessons/ (LESSONS_<date>.md via
night_lessons, state.json, runs.log, run.lock). The only network path is conveyor_api.submit /
collect. Output is one ASCII line; no finding or lesson text is printed or logged here.
Exit 0: written / no findings / already ran / dry. Exit 2: any refusal or failure, never a traceback.
"""
import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLL_S = 60
GIVE_UP_S = 6 * 3600
DAY_S = 86400
OK = ("written", "no_findings", "dry")
BATCH_KEYS = ("custom_id", "model", "messages", "max_tokens", "system")  # conveyor_api.submit refuses any other key


def _load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _utc(ts, fmt):
    return datetime.fromtimestamp(ts, timezone.utc).strftime(fmt)


def _read_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return state if isinstance(state, dict) else {}


def _write_state(path, state):
    _put(path, json.dumps(state).encode("ascii"))


def _put(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, path)


def _since(state, now):
    """The last successful until when it is a plain number in (0, now); else now - 24 h."""
    t = state.get("last_until")
    if type(t) in (int, float) and 0 < t < now:  # bool, str, -0.0, nan, inf and huge ints fail here
        return t
    return now - DAY_S


def _lock(path):
    """A held byte lock on run.lock, or None when another start holds it (freed if a process dies)."""
    import msvcrt
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    except OSError:
        os.close(fd)
        return None
    return fd


def _unlock(fd):
    import msvcrt
    try:
        os.lseek(fd, 0, 0)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def _emit(out, line):
    print(line)
    if out is not None:
        try:
            with open(out / "runs.log", "a", encoding="ascii", newline="\n") as f:
                f.write(line + "\n")
        except OSError:  # the line is already printed; a second one would break the one-line output
            pass


def main(argv=None, *, api=None, lessons=None, base=None, root=None, clock=time.time, sleep=time.sleep):
    """api: conveyor_api (submit, collect, envelopes, report, ApiRefused); root: its ledger root."""
    ctx = {"out": None, "date": "?"}
    try:
        return _main(sys.argv[1:] if argv is None else list(argv), api, lessons, base, root, clock, sleep, ctx)
    except Exception:  # never a traceback; the message may carry text, so it is not printed
        _emit(ctx["out"], f"night {ctx['date']}: error findings=0 requests=0 usd=0.0000")
        return 2


def _main(argv, api, lessons, base, root, clock, sleep, ctx):
    if argv not in ([], ["--dry"]):
        _emit(None, "usage: night_lessons_run.py [--dry]")
        return 2
    dry = argv == ["--dry"]
    api = api or _load("conveyor_api")
    lessons = lessons or _load("night_lessons")
    base = Path(api.main_checkout(HERE.parent) if base is None else base)
    out = base / "build" / "orch" / "lessons"
    out.mkdir(parents=True, exist_ok=True)
    ctx["out"] = out
    now = clock()
    date = ctx["date"] = _utc(now, "%Y-%m-%d")
    idle = "findings=0 requests=0 usd=0.0000"
    fd = _lock(out / "run.lock")
    if fd is None:
        _emit(out, f"night {date}: already ran (locked) {idle}")
        return 0
    try:
        state_path = out / "state.json"
        old = state_path.read_bytes() if state_path.exists() else None
        state = _read_state(state_path)
        if state.get("last_date") == date:
            _emit(out, f"night {date}: already ran {idle}")
            return 0
        since = _since(state, now)
        seen = {"usd": 0.0, "requests": 0, "refused": False, "submitted": False}

        def ledger(purpose, usd, charge):
            if charge:  # the broker booked the reserve at submit; booking here would count twice
                return True
            seen["usd"] = usd
            try:  # the envelope submit enforces: the override file under the same root, if any
                limit = api._envelope_config(api.ROOT if root is None else root)[purpose]
                left = limit - api.report(_utc(now, "%Y-%m"), root=root)[
                    "by_purpose"].get(purpose, 0.0)
            except Exception:
                return False
            return usd <= left

        def send(purpose, requests):
            seen["requests"] = len(requests)
            if dry:
                return None
            # night_lessons adds "temperature"; the broker refuses it, so keep only the keys it accepts
            requests = [{k: r[k] for k in BATCH_KEYS if k in r} if isinstance(r, dict) else r for r in requests]
            seen["submitted"] = True  # set before the call: an unclear submit still blocks a second one
            # booked before submit: a kill during the 6 h poll must not allow a second submit today
            _write_state(state_path, {"last_date": date, "last_until": since})
            try:
                ref = api.submit(purpose, requests, root=root)
            except api.ApiRefused:  # nothing was booked: put state.json back as it was
                seen["submitted"], seen["refused"] = False, True
                if old is None:
                    state_path.unlink()
                else:
                    _put(state_path, old)
                raise
            start = clock()
            while True:
                try:
                    got = api.collect(ref, root=root)
                except Exception:  # ApiRefused "ledger busy" / network: the batch is paid, retry until the deadline
                    got = {"status": "pending"}
                status = got.get("status") if isinstance(got, dict) else None
                if status == "settled":
                    return dict(got["results"])
                if status != "pending" or clock() - start >= GIVE_UP_S:
                    return None  # the reserve stays booked; never a second submit
                sleep(POLL_S)

        reports = base / "build" / "reports"
        with os.scandir(reports):  # night_lessons reads an unlistable dir as empty: fail before the watermark moves
            pass
        s = lessons.run(reports, out, since, now, send, ledger, clock)
        status = "refused" if seen["refused"] else "dry" if dry and s.reason == "send_failed" else s.reason
        if not dry and s.reason in ("written", "no_findings"):
            _write_state(out / "state.json", {"last_date": date, "last_until": now})
        elif not dry and seen["submitted"]:  # paid or unclear: no second submit today, window retried
            _write_state(out / "state.json", {"last_date": date, "last_until": since})
        _emit(out, f"night {date}: {status} findings={s.findings} "
                   f"requests={max(s.requests, seen['requests'])} usd={float(seen['usd']):.4f}")
        return 0 if status in OK else 2
    finally:
        _unlock(fd)


if __name__ == "__main__":
    sys.exit(main())
