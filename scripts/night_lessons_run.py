"""NIGHTRUN1: one night of lessons (scripts/night_lessons.py) with the real broker, once per UTC date.

python scripts/night_lessons_run.py [--dry]

Reads build/reports/ of the main checkout, writes build/orch/lessons/ (LESSONS_<date>.md via
night_lessons, state.json, runs.log, run.lock). The only network path is conveyor_api.submit /
collect. Output is one ASCII line; no finding or lesson text is printed or logged here.
Exit 0: written / no findings / already ran / dry. Exit 2: any refusal or failure, never a traceback.
"""
import contextlib
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
POLL_S = 60
GIVE_UP_S = 6 * 3600
DAY_S = 86400
EXPIRE_S = 48 * 3600 + GIVE_UP_S  # conveyor_api.BATCH_EXPIRE_S plus one poll window
IDLE = "findings=0 requests=0 usd=0.0000"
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
    """Atomic and durable: an exclusive unique temp file beside path, fsync, then replace."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _drop(path):
    with contextlib.suppress(FileNotFoundError):
        path.unlink()


def _live(b, now):
    """A saved batch is resumed only while its ref can still settle (broker expiry + one poll window)."""
    return (isinstance(b, dict) and isinstance(b.get("ref"), str) and isinstance(b.get("sha"), str)
            and all(type(b.get(k)) in (int, float) for k in ("since", "until", "at"))
            and 0 < b["since"] < b["until"] <= b["at"] <= now and now - b["at"] < EXPIRE_S)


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


def main(argv=None, *, api=None, lessons=None, base=None, root=None, clock=time.time, sleep=time.sleep,
         mono=time.monotonic):
    """api: conveyor_api (submit, collect, report, ROOT, _envelope_config, ApiRefused); root: its ledger root."""
    ctx = {"out": None, "date": "?"}
    try:
        code, line = _main(sys.argv[1:] if argv is None else list(argv), api, lessons, base, root,
                           clock, sleep, mono, ctx)
    except (Exception, KeyboardInterrupt):  # never a traceback; the message may carry text, so it is not printed
        code, line = 2, f"night {ctx['date']}: error {IDLE}"
    _emit(ctx["out"], line)  # after the unlock: an unlock failure still prints exactly one line
    return code


def _main(argv, api, lessons, base, root, clock, sleep, mono, ctx):
    if argv not in ([], ["--dry"]):
        return 2, "usage: night_lessons_run.py [--dry]"
    dry = argv == ["--dry"]
    api = api or _load("conveyor_api")
    lessons = lessons or _load("night_lessons")
    base = Path(api.main_checkout(HERE.parent) if base is None else base)
    out = base / "build" / "orch" / "lessons"
    out.mkdir(parents=True, exist_ok=True)
    ctx["out"] = out
    fd = _lock(out / "run.lock")
    try:
        now = clock()  # after the lock: a start that waited on it must not use an older now
        date = ctx["date"] = _utc(now, "%Y-%m-%d")
        if fd is None:
            return 0, f"night {date}: already ran (locked) {IDLE}"
        return _night(dry, api, lessons, base, out, root, now, date, clock, sleep, mono)
    finally:
        if fd is not None:
            _unlock(fd)


def _night(dry, api, lessons, base, out, root, now, date, clock, sleep, mono):
    state_path, replies_path = out / "state.json", out / "replies.json"
    state = _read_state(state_path)
    batch = None if dry else state.pop("batch", None)
    if batch is not None and not _live(batch, now):
        batch = None  # unreadable or past the broker's expiry: no result can come, the window is retried
        _write_state(state_path, state)
        _drop(replies_path)
    if batch is None and state.get("last_date") == date:
        return 0, f"night {date}: already ran {IDLE}"
    if batch is not None:  # a paid batch is collected before anything new is submitted
        since, until = batch["since"], batch["until"]
    else:
        since, until = _since(state, now), now
        if not dry and state.get("last_until") != since:  # the first window start survives a failed night
            state["last_until"] = since
            _write_state(state_path, state)
    seen = {"usd": 0.0, "requests": 0, "refused": False, "batch": batch, "status": None}

    def ledger(purpose, usd, charge):
        if charge or seen["batch"] is not None:  # booked by the broker at submit; a resume books nothing new
            return True
        seen["usd"] = usd
        try:  # the envelope submit enforces: the override file under the same root, if any
            limit = api._envelope_config(api.ROOT if root is None else root)[purpose]
            spent = api.report(_utc(now, "%Y-%m"), root=root)["by_purpose"].get(purpose, 0.0)
        except Exception:
            return False
        return spent + usd <= limit

    def send(purpose, requests):
        seen["requests"] = len(requests)
        if dry:
            return None
        # night_lessons adds "temperature"; the broker refuses it, so keep only the keys it accepts
        requests = [{k: r[k] for k in BATCH_KEYS if k in r} if isinstance(r, dict) else r for r in requests]
        sha = hashlib.sha256(json.dumps(requests, sort_keys=True, default=repr).encode("utf-8")).hexdigest()
        b = seen["batch"]
        if b is not None:
            if b["sha"] != sha:  # the window's reports changed since the submit: these replies are not theirs
                seen["status"] = "mismatch"
                return None
            saved = _read_state(replies_path)
            if saved.get("ref") == b["ref"] and isinstance(saved.get("results"), dict):
                return saved["results"]
            ref = b["ref"]
        else:
            old = state_path.read_bytes()
            # booked before submit: a kill inside submit must not allow a second submit today
            _write_state(state_path, dict(state, last_date=date))
            try:
                ref = api.submit(purpose, requests, root=root)
            except api.ApiRefused:  # nothing was booked: put state.json back as it was
                seen["refused"] = True
                _put(state_path, old)
                raise
            b = seen["batch"] = {"ref": ref, "since": since, "until": until, "at": now, "sha": sha}
            _write_state(state_path, dict(state, last_date=date, batch=b))
        start = mono()
        while True:
            try:
                got = api.collect(ref, root=root)
            except Exception:  # ApiRefused "ledger busy" / network: the batch is paid, retry until the deadline
                got = {"status": "pending"}
            status = got.get("status") if isinstance(got, dict) else None
            if status == "settled":
                results = got.get("results")
                if not isinstance(results, dict):  # settled by an earlier run whose replies never reached disk
                    seen["status"] = "lost"
                    return None
                # the broker hands the results out once: keep them until the proposal is written
                with contextlib.suppress(OSError):  # a failed save must not throw away replies already handed out
                    _put(replies_path, json.dumps({"ref": ref, "results": results}).encode("utf-8"))
                return dict(results)
            if status != "pending":
                seen["status"] = "dead"
                return None
            if mono() - start >= GIVE_UP_S:
                return None  # the batch stays saved: the next start collects it, never a second submit
            sleep(POLL_S)

    reports = base / "build" / "reports"
    if os.path.realpath(reports) != os.path.join(os.path.realpath(base), "build", "reports"):
        return 2, f"night {date}: refused {IDLE}"  # a junction or link would read reports outside the checkout
    with os.scandir(reports):  # night_lessons reads an unlistable dir as empty: fail before the watermark moves
        pass
    s = lessons.run(reports, out, since, until, send, ledger, clock)
    with os.scandir(reports):  # and again after: an unlistable dir during the run must not advance either
        pass
    b = seen["batch"]
    if not dry and s.reason in ("written", "no_findings"):
        _write_state(state_path, dict(state, last_date=date, last_until=until))
        _drop(replies_path)
    elif not dry and b is not None and (seen["status"] is not None or s.reason == "all_refused"):
        # the batch can give nothing more: drop it, no second submit today, the window is retried
        _write_state(state_path, dict(state, last_date=date, last_until=since))
        _drop(replies_path)
    status = "refused" if seen["refused"] else "dry" if dry and s.reason == "send_failed" else s.reason
    return (0 if status in OK else 2), (f"night {date}: {status} findings={s.findings} "
                                        f"requests={max(s.requests, seen['requests'])} usd={float(seen['usd']):.4f}")


if __name__ == "__main__":
    sys.exit(main())
