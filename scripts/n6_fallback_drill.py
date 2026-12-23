"""N6ROLLDRILL1: the R34/G29 fallback-switch rehearsal, entirely in a temp copy.

A temp root it created (marker + token) holds its own build/n6 and build/conveyor; the
real N6 caller (scripts/n6_limited_run.tick, runner write_claim) runs against it with an
injected clock and a fixed Situation, and a fake conveyor mirrors n6_take's refusal order.
The live build/n6/LIMITED_ON, build/conveyor and every real lane are never touched.

  python scripts/n6_fallback_drill.py   runs both modes in fresh temp dirs, prints the receipt
  python scripts/n6_fallback_drill.py --live --slice <id> --begin|--flipped|--end   K260-3: the live observer, an engine
      over dev/n6/DRILL_TABLE.md; it reads the checkout and writes only build/n6/drill_live/, the receipt
      build/n6/fallback_drill.json (its Receipt section says when), and while it runs its lock build/n6/fallback_drill.lock. It never creates or removes LIMITED_ON, a switch or a lease file.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jarvis import n6_deps, n6_lease  # noqa: E402
from jarvis.contracts import AttemptState  # noqa: E402
from jarvis.work_supervisor import DEFAULT_POLICY, Situation  # noqa: E402

if "n6_limited_run" not in sys.modules:  # dataclasses resolves annotations through sys.modules
    _spec = importlib.util.spec_from_file_location("n6_limited_run", ROOT / "scripts" / "n6_limited_run.py")
    sys.modules["n6_limited_run"] = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(sys.modules["n6_limited_run"])
lr = sys.modules["n6_limited_run"]

MARKER = ".n6drill"
T0, TTL = 1_800_000_000.0, 600.0  # synthetic clock: only the live lock's "at" is wall time
# The conveyor's protected_path + PROTECTED_FILES (scripts/conveyor.py), not imported: a lane there is protected-range.
PROTECTED = (".github/workflows/", ".claude/", "data/", "dev/dashboard/")
PROTECTED_FILES = {"scripts/conveyor.py", "scripts/test_parallel.py", "scripts/ci.ps1", "scripts/quality.ps1"}
PROTECTED_EXT = (".pem", ".key", ".p12", ".pfx", ".crt", ".cer", ".db", ".sqlite", ".sqlite3")
SIT = Situation.from_dict({"operator_pause": False, "policy": DEFAULT_POLICY,
                           "memory": {"free_gb": 8.0, "held": False},
                           "quota": {"used_pct": 10, "line_pct": 10, "hour": 12}})
NOT_STARTED = "not_started"


class DrillRefused(Exception):
    """The drill will not run here (not its temp dir, or a T2/protected-range lane in flight)."""


class DrillFailed(AssertionError):
    """An invariant broke: a slice lost, doubled, or N6 not restored."""


def _real(p: Path | str) -> Path:
    return Path(os.path.realpath(p))  # one form on both sides: 8.3 TEMP names never break containment


def make_root() -> tuple[Path, str]:
    """A fresh temp root marked with a random token only this caller knows."""
    root = _real(tempfile.mkdtemp(prefix="n6drill-"))
    token = secrets.token_hex(16)
    (root / MARKER).write_text(token, encoding="utf-8")
    return root, token


def guard(root: Path | str, token: str) -> Path:
    """The root, only if it is a temp dir make_root created (under TEMP, outside the repo, token matches)."""
    r, tmp, repo = _real(root), _real(tempfile.gettempdir()), _real(ROOT)
    if tmp not in r.parents:
        raise DrillRefused(f"not a temp dir: {r}")
    if r == repo or repo in r.parents or r in repo.parents:
        raise DrillRefused(f"inside the repo: {r}")
    try:
        mark = (r / MARKER).read_text(encoding="utf-8")
    except OSError:
        raise DrillRefused(f"no drill marker: {r}") from None
    if not secrets.compare_digest(mark, token):
        raise DrillRefused(f"drill marker mismatch: {r}")
    return r


def cleanup(root: Path | str, token: str) -> None:
    shutil.rmtree(guard(root, token))  # the guard first: never an unguarded delete


def _get(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def receipt_id(sid: str) -> str:
    """The fake conveyor's fixed lane id per slice (8 hex, like lanes.json "id"): N6EVT1 records
    the finished slice under it, so the drill exercises the receipt path production takes."""
    return hashlib.sha256(sid.encode("utf-8")).hexdigest()[:8]


class Drill:
    def __init__(self, root: Path | str, token: str, slices=(("S1", "T1"), ("S2", "T1"))):
        self.root = guard(root, token)
        self.n6, self.conv = self.root / "build" / "n6", self.root / "build" / "conveyor"
        self.started_dir = self.conv / "inbox" / "started"
        self.started_dir.mkdir(parents=True, exist_ok=True)
        self.n6.mkdir(parents=True, exist_ok=True)
        self.clock = T0
        self.steps: list[str] = []
        self.starts: dict[str, int] = {}  # conveyor starts per slice (dispatch or claim)
        self.claims: dict[str, int] = {}  # N6 claims per slice
        if not (self.conv / "backlog.json").exists():
            lr._put(self.conv / "backlog.json", {"slices": [
                {"id": s, "tier": t, "n6": True, "depends_on": []} for s, t in slices]})
        if not (self.conv / "lanes.json").exists():
            lr._put(self.conv / "lanes.json", {})

    # -- state ---------------------------------------------------------------------------
    def tiers(self) -> dict[str, object]:
        data = _get(self.conv / "backlog.json")
        return {s["id"]: s.get("tier") for s in data["slices"]}

    def lanes(self) -> dict:
        return _get(self.conv / "lanes.json")

    def started(self, sid: str) -> list[Path]:
        return [p for p in self.started_dir.iterdir() if p.name[16:] == f"{sid}.md"]

    def log(self, who: str, notes) -> None:
        self.steps += [f"{who}: {n}" for n in (notes if isinstance(notes, list) else [notes]) if n]

    def switch(self, on: bool) -> None:
        flag = self.n6 / "LIMITED_ON"  # the temp copy's switch, never the live one
        if on:  # N6GATE2 (K183): a signed record bound to a temp Faz 1 sign-off, never an empty file
            (self.n6 / "signoff").mkdir(exist_ok=True)
            lr._put(self.n6 / "signoff" / "drill.json",
                    {"id": "drill", "decision": "K171", "signed_at": "2026-01-01T00:00:00Z"})
            lr._put(flag, {"signoff_id": "drill", "decision": "K171", "opened_at": "2026-01-01T00:00:00Z"})
        else:
            flag.unlink(missing_ok=True)
        self.log("operator", f"fallback switch {'back to N6' if on else 'flipped to the conveyor'}")

    def ports(self):
        return lr.Ports(now=lambda: self.clock, verify=lambda sha: True, tier=self.tiers().get,
                        situation=lambda sid: SIT, run=lambda sid, lease: lr.write_claim(self.n6, lease),
                        ttl_s=TTL, receipt=receipt_id)

    def tick(self) -> list[str]:
        notes = lr.tick(self.root, self.ports())  # the real N6 LIMITED caller
        self.log("n6", notes)
        for n in notes:
            if n.endswith(": claimed for the conveyor"):
                sid = n.split(":", 1)[0]
                self.claims[sid] = self.claims.get(sid, 0) + 1
        return notes

    def resolve(self, sid: str, epoch: int) -> str:
        """N6's claim (intent) against the conveyor's answer (receipt), read from the temp state.
        No receipt while the conveyor has the slice is UNKNOWN_OUTCOME: never retried blind."""
        r = _get(self.n6 / "claim_result.json")
        if isinstance(r, dict) and r.get("epoch") == epoch and r.get("slice_id") == sid:
            return "started" if r.get("state") == "started" else "refused"
        return AttemptState.UNKNOWN_OUTCOME.value if lr._conveyor_has(self.root, sid) else NOT_STARTED

    # -- the fake conveyor -------------------------------------------------------------------
    def _start(self, sid: str) -> None:
        lanes = self.lanes()
        lanes[sid] = {"id": receipt_id(sid), "status": None, "finished": False}
        lr._put(self.conv / "lanes.json", lanes)
        (self.started_dir / f"{int(self.clock):015d}-{sid}.md").write_text(sid, encoding="utf-8")
        self.starts[sid] = self.starts.get(sid, 0) + 1

    def take(self, crash_before_answer: bool = False) -> str | None:
        """scripts/conveyor.py n6_take's refusal order, under the lease lock: the answer to an
        open claim, or None (no claim, lock busy, already answered, or crashed before answering)."""
        claim = _get(self.n6 / "claim.json")
        if not isinstance(claim, dict):
            return None
        lease = n6_lease.Lease(**claim)
        sid, lease_path = lease.slice_id, self.n6 / "lease.json"
        with n6_lease._locked(lease_path) as got:
            if not got or self.resolve(sid, lease.epoch) in ("started", "refused"):
                return None  # lock busy, or this claim is already answered
            states = {e["id"]: e["state"] for e in n6_deps._read(self.n6 / "deps.json")}
            if not (self.n6 / "LIMITED_ON").is_file():
                reason = "switch off"
            elif lr.INT_RE.match(sid):
                reason = "int"
            elif states.get(sid) != "started":
                reason = "not started"
            elif not n6_lease.check(lease_path, lease, self.clock):
                reason = "lease lost"
            elif self.tiers().get(sid) != "T1":
                reason = "not T1"
            elif lr._conveyor_has(self.root, sid):
                reason = "already running"
            else:
                reason = ""
                self._start(sid)
                if crash_before_answer:
                    self.log("conveyor", f"{sid}: started, crashed before the answer")
                    return None
            state = "refused" if reason else "started"
            lr._put(self.n6 / "claim_result.json",
                    {"epoch": lease.epoch, "slice_id": sid, "state": state, "reason": reason})
        self.log("conveyor", f"{sid}: claim {state}{f' ({reason})' if reason else ''}")
        return state

    def dispatch(self) -> str | None:
        """The fallback conveyor's own pass (switch off), cap 1: the first backlog slice that no
        live lease, open claim or conveyor record already holds. State-based, never blind.
        Like pick_slice (scripts/conveyor.py:4322) it never starts an n6:true slice itself."""
        if lr.switch_on(self.root):
            return None
        claim = _get(self.n6 / "claim.json")
        lease_path = self.n6 / "lease.json"
        with n6_lease._locked(lease_path) as got:
            live = n6_lease.live_slices(lease_path, self.clock)
            if not got or live is n6_lease.HELD_ALL:
                return None
            n6_only = {s["id"] for s in _get(self.conv / "backlog.json")["slices"] if s.get("n6") is True}
            for sid in self.tiers():
                if sid in n6_only or sid in live or (isinstance(claim, dict) and claim.get("slice_id") == sid) \
                        or lr._conveyor_has(self.root, sid):
                    continue
                self._start(sid)
                self.log("conveyor", f"{sid}: dispatched by the fallback conveyor")
                return sid
        return None

    def finish(self, sid: str, status: str = "PASS") -> None:
        lanes = self.lanes()
        old = lanes.get(sid)
        lanes[sid] = {**(old if isinstance(old, dict) else {}), "status": status, "finished": True}  # keeps the receipt id
        lr._put(self.conv / "lanes.json", lanes)
        self.log("conveyor", f"{sid}: lane finished {status}")

    # -- the drill -----------------------------------------------------------------------
    def preflight(self) -> None:
        """Refuse while any unfinished lane is not T1 (T2, unknown) or touches a protected path."""
        backlog = {s["id"]: s for s in reversed(_get(self.conv / "backlog.json")["slices"])}  # first wins, like the conveyor
        for sid, ln in self.lanes().items():
            if isinstance(ln, dict) and ln.get("finished"):
                continue
            entry = backlog.get(sid, {})
            if entry.get("tier") != "T1":
                raise DrillRefused(f"{sid}: a {entry.get('tier') or 'non-T1'} lane is in flight")
            if not isinstance(ln, dict):
                raise DrillRefused(f"{sid}: unreadable lane record")
            files = [*_files(sid, ln), *_files(sid, entry)]
            hit = [f for f in files if _protected(f)]
            if hit:
                raise DrillRefused(f"{sid}: a protected-range lane is in flight ({hit[0]})")

    def snap(self) -> dict:
        lease = n6_lease._read(self.n6 / "lease.json")
        claim = _get(self.n6 / "claim.json")
        return {
            "switch": "N6" if lr.switch_on(self.root) else "conveyor",
            "lease": None if not isinstance(lease, dict) else {
                "slice": lease["slice_id"], "epoch": lease["epoch"], "live": lease["expires"] > self.clock},
            "deps": {e["id"]: e["state"] for e in n6_deps._read(self.n6 / "deps.json")},
            "lanes": {k: {"finished": v.get("finished"), "status": v.get("status")}
                      for k, v in self.lanes().items()},
            "started": sorted(p.name for p in self.started_dir.iterdir()),
            "claim": None if not isinstance(claim, dict) else {"slice": claim["slice_id"], "epoch": claim["epoch"]},
            "claim_result": _get(self.n6 / "claim_result.json"),
        }

    def run(self) -> dict:
        """Flip the switch while N6's started S1 runs; the conveyor finishes it exactly once;
        switching back restores N6 (it claims S2, never S1 again)."""
        self.preflight()
        self.switch(True)
        _expect(self.tick(), ["S1: claimed for the conveyor"])
        epoch0 = _get(self.n6 / "claim.json")["epoch"]
        _expect(self.take(), "started")
        before = self.snap()
        self.clock += 60
        self.switch(False)  # the flip, with S1 in progress
        _expect(self.tick(), ["S1: running"])
        _expect(self.dispatch(), None)  # S1 is N6's: the conveyor finishes it, never starts it twice
        self.clock += 60
        self.finish("S1")
        _expect(self.tick(), ["S1: PASS"])
        after = self.snap()
        _expect(len(self.started("S1")), 1)
        _expect(self.starts, {"S1": 1})
        _expect(self.claims, {"S1": 1})
        _expect(after["lanes"].get("S1"), {"finished": True, "status": "PASS"})
        _expect((after["deps"].get("S2"), "S2" in after["lanes"]), ("pending", False))  # not lost
        self.clock += 60
        self.switch(True)
        _expect(self.tick(), ["S2: claimed for the conveyor"])
        restored = self.snap()
        if not restored["claim"] or restored["claim"]["epoch"] <= epoch0:
            raise DrillFailed(f"N6 not restored on a fresh epoch: {restored['claim']}")
        _expect(self.claims, {"S1": 1, "S2": 1})
        receipt = {"drill": "N6ROLLDRILL1", "mode": "finish", "before": before, "after": after,
                   "restored": restored, "counts": {"conveyor_starts": self.starts, "n6_claims": self.claims},
                   "steps": self.steps, "verdict": "PASS"}
        lr._put(self.n6 / "drill_receipt.json", receipt)
        return receipt

    def stop(self) -> dict:
        """N6ROWG29 (G29): N6 stops mid-run (no tick after the flip, its lease expires unrenewed);
        the fallback conveyor finishes S1 once and starts a non-n6 S3 once; S2 waits for N6 (not
        lost); N6 back records S1's PASS without re-claiming it and claims S2 on a fresh epoch."""
        self.preflight()  # before the S3 entry below: it must not give an in-flight S3 lane a T1 tier
        backlog = _get(self.conv / "backlog.json")
        if "S3" not in self.tiers():
            if lr._conveyor_has(self.root, "S3"):  # a lane or started marker with no tier: never whitewash it
                raise DrillRefused("S3: the conveyor already has it without a backlog entry")
            backlog["slices"].append({"id": "S3", "tier": "T1", "n6": False, "depends_on": []})
            lr._put(self.conv / "backlog.json", backlog)
        self.switch(True)
        _expect(self.tick(), ["S1: claimed for the conveyor"])
        epoch0 = _get(self.n6 / "claim.json")["epoch"]
        _expect(self.take(), "started")
        before = self.snap()
        self.switch(False)  # the flip; N6 stops here: no tick until it is back
        self.clock += TTL + 1  # its lease expires unrenewed
        _expect(self.dispatch(), "S3")  # the conveyor takes over without N6
        _expect(self.dispatch(), None)  # S1 has a conveyor record, S3 runs, S2 is N6's: nothing twice
        self.clock += 60
        self.finish("S1")
        self.finish("S3")
        after = self.snap()
        _expect(self.starts, {"S1": 1, "S3": 1})
        _expect([len(self.started(s)) for s in ("S1", "S3")], [1, 1])
        _expect((after["deps"].get("S1"), after["deps"].get("S2"), "S2" in after["lanes"]),
                ("started", "pending", False))  # S1 awaits N6's record, S2 is not lost
        self.clock += 60
        self.switch(True)
        _expect(self.tick(), ["S1: PASS"])  # the conveyor's finish, recorded once, never re-claimed
        self.clock += 60
        _expect(self.tick(), ["S2: claimed for the conveyor"])
        restored = self.snap()
        _expect(restored["deps"].get("S1"), "done")
        if not restored["claim"] or restored["claim"]["slice"] != "S2" or restored["claim"]["epoch"] <= epoch0:
            raise DrillFailed(f"N6 not restored on a fresh epoch: {restored['claim']}")
        _expect(self.claims, {"S1": 1, "S2": 1})
        _expect(self.starts, {"S1": 1, "S3": 1})
        receipt = {"drill": "N6ROWG29", "mode": "stop", "before": before, "after": after,
                   "restored": restored, "counts": {"conveyor_starts": self.starts, "n6_claims": self.claims},
                   "steps": self.steps, "verdict": "PASS"}
        lr._put(self.n6 / "drill_receipt.json", receipt)
        return receipt


def _files(sid: str, rec: dict) -> list:
    """A record's "files" as a list of str; any other shape refuses (a str "riotx" would spread into letters)."""
    files = rec.get("files")
    if files is None:
        return []
    if not isinstance(files, list) or not all(isinstance(f, str) for f in files):
        raise DrillRefused(f"{sid}: unreadable files value {files!r:.80}")
    return files


def _conveyor_protected(path: str) -> bool:
    """scripts/conveyor.py protected_path + PROTECTED_FILES, copied exactly (not imported: keeps the drill out of it)."""
    p = path.replace("\\", "/").lower()
    base = p.rsplit("/", 1)[-1]
    return (p in PROTECTED_FILES or base == "uv.lock" or base.startswith(".env")
            or p.startswith(("data/", "dev/dashboard/")) or p.startswith((".github/workflows/", ".claude/"))
            or "/.jarvis/" in "/" + p or any(s.startswith("riot") for s in p.split("/"))
            or base.endswith(PROTECTED_EXT))


def _protected(path: str) -> bool:
    """_conveyor_protected on the raw path (a superset by construction: folding below can split ".env／x"), or,
    fail closed: case-insensitive, either separator, "." segments
    dropped, Win32 trailing dots/spaces dropped per segment, unicode compatibility forms, marks and format chars folded;
    empty, absolute, ".."-like, drive/stream (":"), glob or 8.3 ("~") paths and ancestors of a protected path count."""
    if _conveyor_protected(path):
        return True
    p = "".join(ch for ch in unicodedata.normalize("NFKD", path.casefold())
                if not unicodedata.combining(ch) and unicodedata.category(ch) != "Cf")
    raw = p.replace("\\", "/").strip().split("/")
    # any "..", "...", ".. " or ". " segment may climb or alias once Win32 trims dots/spaces: fail closed
    if raw[0] == "" or any(s not in ("", ".") and not s.rstrip(". ") for s in raw) or any(ch in p for ch in ":*?[~"):
        return True
    segs = [t for t in (s.rstrip(". ") for s in raw) if t]
    if not segs:
        return True
    p, base = "/".join(segs), segs[-1]
    known = PROTECTED + tuple(PROTECTED_FILES)
    return (p in PROTECTED_FILES or (p + "/").startswith(PROTECTED) or any(x.startswith(p + "/") for x in known)
            or base == "uv.lock" or base.startswith(".env")
            or ".jarvis" in segs or any(s.startswith("riot") for s in segs) or base.endswith(PROTECTED_EXT))


def _expect(got: object, want: object) -> None:
    if got != want:
        raise DrillFailed(f"expected {want!r}, got {got!r}")


# -- K260-3 live observer: classify by dev/n6/DRILL_TABLE.md rows (scripts/n6_drill_table.py), never by hand --
if "n6_drill_table" not in sys.modules:
    _tspec = importlib.util.spec_from_file_location("n6_drill_table", ROOT / "scripts" / "n6_drill_table.py")
    sys.modules["n6_drill_table"] = importlib.util.module_from_spec(_tspec)
    _tspec.loader.exec_module(sys.modules["n6_drill_table"])
table = sys.modules["n6_drill_table"]
CAP = 1 << 20  # CK09: a record over 1 MiB is unreadable, never read whole
CONVEYOR_CAP = 64 << 20  # the conveyor's own two state files grow with its history (22 Dec: 2.5 and 9.3 MB)
SID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
# begin refuses a state the end could never count: two holders, bad or contradicting records, N6 not holding the
# slice, unknown
BEGIN_REFUSE = frozenset({"DT06", "DT09", "DT10", "DT11", "DT12", "DT14", "DT17", "DT19", "DT20", "DT21"})


def _pairs(pairs: list) -> dict:
    out = {}
    for k, v in pairs:
        if k in out:  # DT12: a duplicate key is unreadable, never last-wins
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _const(name: str) -> None:
    raise ValueError(f"non-finite number {name}")


def read_json(path: Path) -> tuple:
    """(value, None); (None, None) when absent; else (None, "unreadable" | "dangling"). Capped, strict UTF-8, no BOM,
    no duplicate key, no NaN, no JSON null, no link or reparse point (CK09, DT12, DT20)."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, None
    except OSError:
        return None, "unreadable"
    reparse = getattr(st, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    if stat.S_ISLNK(st.st_mode) or reparse:
        return None, ("unreadable" if os.path.exists(path) else "dangling")
    if not stat.S_ISREG(st.st_mode):
        return None, "unreadable"
    try:
        big = path.parent.name == "conveyor" and path.name in ("backlog.json", "lanes.json", "autopilot.json")
        cap = CONVEYOR_CAP if big else CAP
        with open(path, "rb") as f:
            raw = f.read(cap + 1)
        if len(raw) > cap or raw.startswith(b"\xef\xbb\xbf"):
            return None, "unreadable"
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_const)
    except (OSError, ValueError, RecursionError):
        return None, "unreadable"
    return (None, "unreadable") if value is None else (value, None)


def _inside(root: Path, p: Path) -> bool:
    base, r = _real(root), _real(p)
    return r == base or base in r.parents


def _deps(raw) -> dict | None:
    """deps.json as {id: state}; None when it is not the store's shape (bad entry, duplicate id)."""
    if not (isinstance(raw, dict) and type(raw.get("version")) is int and raw["version"] == 1
            and isinstance(raw.get("backlog"), list)):
        return None
    out = {}
    for e in raw["backlog"]:
        try:
            if n6_deps._entry(e) is None:  # the store's own entry check (keys, types, sha)
                return None
        except Exception:  # any refusal is an unreadable record: fail closed
            return None
        if not isinstance(e, dict) or not isinstance(e.get("id"), str) or e["id"] in out \
                or e.get("state") not in table.DEP_STATES:
            return None
        out[e["id"]] = e["state"]
    return out


def _lane_rec(v: dict) -> dict:
    fin, status = v.get("finished"), v.get("status")
    verdict = status.strip().upper() if isinstance(status, str) else None
    return {"id": v.get("id"),
            "fin": "missing" if "finished" not in v else "true" if fin is True else "false" if fin is False else "other",
            "verdict": "good" if verdict in lr.GOOD else "bad" if verdict in lr.BAD else "other"}


def _lanes(raw) -> dict | None:
    """lanes.json as {lane: judged fields}; None when it is absent or not the conveyor's shape."""
    if not (isinstance(raw, dict) and all(isinstance(v, dict) and isinstance(v.get("id"), (str, type(None)))
                                          for v in raw.values())):
        return None
    return {k: _lane_rec(v) for k, v in raw.items()}


def _held_rec(raw, last: str):
    """claim/lease (owner) or claim_result (state) as the engine's {slice_id, epoch, last}; False on a bad shape."""
    if raw is None:
        return None
    if not (isinstance(raw, dict) and isinstance(raw.get("slice_id"), str) and type(raw.get("epoch")) is int
            and isinstance(raw.get(last), str)):
        return False
    if last == "state" and raw[last] not in ("started", "refused", ""):  # the conveyor writes two; "" is DT10
        return False
    return {"slice_id": raw["slice_id"], "epoch": raw["epoch"], last: raw[last]}


def live_snap(root: Path) -> tuple:
    """(snapshot, backlog, lanes): the live state read once, as one engine snapshot (n6_drill_table.SNAP_KEYS) and the
    two raw records it was built from, for live_preflight. What is absent or unreadable is named, never guessed. Known
    limit: a bare-list backlog.json is refused, though the conveyor loads it too; the live file is a dict with "slices"."""
    n6, conv = root / "build" / "n6", root / "build" / "conveyor"
    bad: list[str] = []
    dangling: list[str] = []

    def get(p: Path, must: bool = True) -> object:
        value, err = read_json(p)
        if err or (must and value is None):  # these files are never deleted: absent is a lost record, not "none"
            (dangling if err == "dangling" else bad).append(p.name)
        return value

    def switch() -> str:
        gone = get(n6 / "LIMITED_ON", must=False) is None and "LIMITED_ON" not in (*bad, *dangling)
        # only a LIMITED_ON that is confirmed absent is the flip; one there with a refused gate proves nothing (DT16).
        # lr.switch_on is off under PAUSE too, and a pause is no flip to the conveyor
        return "N6" if lr.n6_gate.limited_gate(root).on else "conveyor" if gone else "unknown"

    first = switch()  # before the records: a slice that they still show open was open with the switch like this
    raw = get(n6 / "deps.json")
    deps = _deps(raw)
    if raw is not None and deps is None:
        bad.append("deps.json")
    backlog = get(conv / "backlog.json")
    rows = backlog.get("slices") if isinstance(backlog, dict) else None
    if backlog is not None and not (isinstance(rows, list) and rows and all(
            isinstance(s, dict) and isinstance(s.get("id"), str) for s in rows)):
        bad.append("backlog.json")
    # DT19: two reads in one snapshot must agree on what the table judges; a poll rewrites updated_at all the time
    raw1, raw2 = get(conv / "lanes.json"), get(conv / "lanes.json")
    lanes, again = _lanes(raw1), _lanes(raw2)
    if (raw1 is not None and lanes is None) or (raw2 is not None and again is None):
        bad.append("lanes.json")
    started = _real(root) / "build" / "conveyor" / "inbox" / "started"
    markers = []
    try:
        with os.scandir(started) as it:
            entries = sorted((e.name, e.is_file(follow_symlinks=False)) for e in it)
        markers = [name for name, plain in entries if plain]  # a directory proves no start
        if not all(plain for _, plain in entries):  # the conveyor writes files only
            bad.append("inbox/started")
    except FileNotFoundError:  # missing or dangling: an anomaly, never "no markers"
        dangling.append("inbox/started")
    except OSError:
        bad.append("inbox/started")
    if _real(started) != started:  # a redirected dir hides the markers the conveyor wrote
        dangling.append("inbox/started")
    held = {}
    for key, name, last in (("claim", "claim.json", "owner"), ("lease", "lease.json", "owner"),
                            ("result", "claim_result.json", "state")):
        rec = get(n6 / name, must=key == "lease")  # a settled slice drops claim and result
        held[key] = _held_rec(rec, last)
        if key == "lease" and rec is not None and n6_lease._valid(rec) is None:  # the store's own lease check
            held[key] = False
        if held[key] is False:
            bad.append(name)
            held[key] = None
    return ({"switch": first if switch() == first else "unknown", "deps": deps, "lanes": lanes, "markers": markers,
             **held, "unreadable": sorted(set(bad)), "lanes_differ": lanes != again, "dangling": sorted(set(dangling)),
             "escapes": not all(_inside(root, p) for p in (n6, conv, n6 / "drill_live", conv / "inbox" / "started"))},
            backlog, raw1)


def live_preflight(backlog, lanes) -> dict:
    """Drill.preflight on the records live_snap read: refuse while any lane not finished true is not T1 or touches a
    protected path. Returns the backlog rows by id."""
    if not isinstance(backlog, dict) or not isinstance(backlog.get("slices"), list) or not isinstance(lanes, dict):
        raise DrillRefused("backlog.json or lanes.json missing or unreadable")
    by_id = {s["id"]: s for s in reversed(backlog["slices"]) if isinstance(s, dict) and isinstance(s.get("id"), str)}
    for sid, ln in lanes.items():
        if isinstance(ln, dict) and ln.get("finished") is True:
            continue
        entry = by_id.get(sid, {})
        if entry.get("tier") != "T1":
            raise DrillRefused(f"{sid}: a {entry.get('tier') or 'non-T1'} lane is in flight")
        if not isinstance(ln, dict):
            raise DrillRefused(f"{sid}: unreadable lane record")
        hit = [f for f in [*_files(sid, ln), *_files(sid, entry)] if _protected(f)]
        if hit:
            raise DrillRefused(f"{sid}: a protected-range lane is in flight ({hit[0]})")
    return by_id


AUTO_UNREAD = "build/conveyor/autopilot.json is unreadable, so no id is known to stand in backlog.json alone"


def _auto_ids(root: Path) -> set | None:
    """The slice ids in the autopilot state; None when it is there but unreadable. Absent is a fresh autopilot."""
    auto, err = read_json(root / "build" / "conveyor" / "autopilot.json")
    if auto is None and not err:
        return set()
    lists = [auto.get(k, []) for k in ("slices", "chain_slices")] if isinstance(auto, dict) else [None]
    if not all(isinstance(rows, list) and all(isinstance(r, dict) and isinstance(r.get("id"), str) for r in rows)
               for rows in lists):
        return None
    return {r["id"] for rows in lists for r in rows}


def _row_clash(sid: str, snap: dict, backlog: dict, auto_ids: set | None) -> str:
    """Why the backlog.json row judged here may not be the row that runs, or "". The conveyor runs the first valid row
    of an id, autopilot rows first: so the drilled id stands exactly once in backlog.json, and no id the drill relies on
    (an open baseline slice, a lane in flight) has a second row anywhere. auto_ids None (unreadable): backlog.json alone."""
    relied = {sid, *(s for s, v in (snap["deps"] or {}).items() if v in ("pending", "started")),
              *(s for s, ln in (snap["lanes"] or {}).items() if ln["fin"] != "true")}
    ids = Counter(r.get("id") for r in backlog["slices"] if isinstance(r, dict))
    for s in sorted(relied):
        n, auto = ids[s], s in (auto_ids or ())
        if n > 1 or auto or (s == sid and n != 1):
            where = "in an unknown number" if auto_ids is None else "also" if auto else "not"
            return (f"{s} stands {n} times in build/conveyor/backlog.json and {where} in "
                    f"autopilot.json (slices, chain_slices): the row judged here may not be the row that runs")
    return ""


def _off_starts() -> bool:
    """Whether scripts/conveyor.py says that it starts a pending N6 slice once the switch is off."""
    # shortcut: this is the code beside this script, not the running conveyor; compare versions if the two can differ
    try:
        return getattr(importlib.import_module("scripts.conveyor"), "N6_OFF_STARTS", None) is True
    except Exception:  # a conveyor that does not import starts nothing: fail closed
        return False


def _named(snap: dict) -> set:
    """The slice ids that claim, lease and claim_result name. The conveyor's own manager lease names no slice."""
    return {v["slice_id"] for k in ("claim", "lease", "result") if (v := snap[k]) is not None
            and not (k == "lease" and v["owner"] == "conveyor" and v["slice_id"] == "manager")}


def _never_counted(rows: dict, before: dict) -> list:
    """Baseline slices (the drilled one is DT17 by then) that can only end NOT_YET, or as a loss the drill did not cause."""
    out = [f"{s} (held, but not in deps.json)" for s in sorted(_named(before) - set(before["deps"]))]
    starts = "pending" not in before["deps"].values() or _off_starts()
    for s, state in before["deps"].items():
        ln = (before["lanes"] or {}).get(s)
        if state == "pending" and rows.get(s, {}).get("held"):
            out.append(f"{s} (pending and held)")
        elif state in ("pending", "started") and ln and ln["fin"] == "true":
            out.append(f"{s} ({state}, its lane had already finished)")
        elif state in ("pending", "started") and ln and ln["fin"] == "other":
            out.append(f"{s} ({state}, its lane's finished is neither true nor false)")
        elif state == "pending" and not starts:
            out.append(f"{s} (pending, and scripts/conveyor.py has no N6_OFF_STARTS = True: nothing starts it after the flip)")
    return out


def _out(root: Path, sid: str) -> Path:
    if not isinstance(sid, str) or not SID_RE.fullmatch(sid):
        raise DrillRefused(f"bad slice id {sid!r:.80}")
    out = root / "build" / "n6" / "drill_live"
    if not _inside(root, out) or _real(out) != out:  # a junction/link at drill_live (e.g. into data/) is refused too
        raise DrillRefused(f"drill_live leaves the checkout: {_real(out)}")
    return out


def _link_new(path: Path, obj: dict) -> None:
    """Create path with its whole content in one step; FileExistsError when anything is there."""
    # once linked the record is published: a failed cleanup must not report it as failed
    with tempfile.TemporaryDirectory(dir=path.parent, ignore_cleanup_errors=True) as tmp:
        lr._put(Path(tmp) / path.name, obj)
        os.link(Path(tmp) / path.name, path)


UTC = "%Y-%m-%dT%H:%M:%SZ"


def _utc() -> str:
    return datetime.now(timezone.utc).strftime(UTC)


def _unlock(lock: Path, mine: dict) -> None:
    """Remove our own lock and never another run's. It must not raise: the verdict is already published."""
    for _ in range(20):  # Windows refuses the delete while a refused run still reads the file
        held, err = read_json(lock)
        if not err and held != mine:
            return
        if not err:
            try:
                os.unlink(lock)
                return
            except OSError:
                pass
        time.sleep(0.05)
    _say(f"{lock} could not be removed: delete it by hand", sys.stderr)


@contextlib.contextmanager
def _locked(root: Path):
    """One live begin, flipped or end at a time, whatever the slice: they share the state they judge and the receipt."""
    lock = root / "build" / "n6" / "fallback_drill.lock"
    mine = {"pid": os.getpid(), "at": _utc(), "token": secrets.token_hex(16)}
    try:
        _link_new(lock, mine)
    except FileExistsError:
        held, _ = read_json(lock)
        held = held if isinstance(held, dict) else {}
        raise DrillRefused(f"{lock} exists: a drill run holds it (pid {held.get('pid')!r:.20}, since "
                           f"{held.get('at')!r:.30}); delete it by hand only when that process is gone") from None
    except OSError as e:
        raise DrillRefused(f"cannot take {lock}: {e}") from None
    try:
        yield
    finally:
        _unlock(lock, mine)


def _records(out: Path, sid: str) -> list:
    """The names one begin record has in its life: begin, judging (reserved by an end), judged (PASS or FAIL); and its
    flipped record, which stays beside each of them."""
    return [out / f"{sid}.{k}.json" for k in ("begin", "judging", "judged", "flipped")]


def _flat(v: object, left: int = 20) -> bool:
    """Nested no deeper than any drill record is: a deeper one can still be read, but not always written again."""
    kids = v.values() if isinstance(v, dict) else v if isinstance(v, list) else ()
    return left > 0 and all(_flat(k, left - 1) for k in kids)


def _publish(root: Path, sid: str, path: Path, obj: dict, new: bool = False) -> None:
    """Write one drill record; drill_live is checked again right before the write. new: never replace a record.
    Accepted limit: somebody with write access to build/n6 who swaps a folder in the same moment still redirects it."""
    _out(root, sid).mkdir(parents=True, exist_ok=True)
    _out(root, sid)
    try:
        (_link_new if new else lr._put)(path, obj)
    except RecursionError:
        raise DrillRefused(f"{path.name} is nested too deep to be written") from None
    except FileExistsError:
        if not new:
            raise
        raise DrillRefused(f"{path.name} exists: a drill of {sid} already began") from None


def live_begin(root: Path | str, sid: str) -> dict:
    """K260-3 begin, before the flip: preflight, refuse unless N6 holds the drilled slice, snapshot to drill_live."""
    root = _real(root)
    out = _out(root, sid)
    with _locked(root):
        return _begin(root, sid, out / f"{sid}.begin.json")


def _begin(root: Path, sid: str, path: Path) -> dict:
    for p in _records(path.parent, sid):
        if os.path.lexists(p):
            raise DrillRefused(f"{p.name} exists: a drill of {sid} already began")
    before, backlog, lanes = live_snap(root)
    rows = live_preflight(backlog, lanes)
    if os.path.lexists(root / "build" / "conveyor" / "PAUSE"):
        raise DrillRefused("build/conveyor/PAUSE is there: N6 does nothing under it, so no drill begins; remove it")
    refuse = sorted(BEGIN_REFUSE.intersection(table.classify(
        {"sid": sid, "drilled": True, "begin": before, "end": before})))
    if before["switch"] != "N6" or refuse:
        raise DrillRefused(f"not a drillable N6 state: switch {before['switch']}, rows {refuse}")
    stuck = _never_counted(rows, before)
    if stuck:
        raise DrillRefused(f"release or settle these N6 slices first, the end could never count them: {', '.join(stuck)}")
    auto_ids = _auto_ids(root)
    clash = AUTO_UNREAD if auto_ids is None else _row_clash(sid, before, backlog, auto_ids)
    if clash:
        raise DrillRefused(clash)
    rec = {"kind": "live_begin", "id": secrets.token_hex(16), "slice_id": sid, "root": str(root), "before": before}
    size = len(json.dumps(rec))  # what lr._put writes: ASCII, one byte a character
    if size > CAP:
        raise DrillRefused(f"the begin record is {size} bytes, over the {CAP} that --end reads: nothing written")
    _publish(root, sid, path, rec, new=True)
    return rec


def _begun(root: Path, sid: str, out: Path) -> dict:
    """The begin record of a drill that is neither judged nor being judged; anything else refuses by name."""
    begin, judging, judged, _ = _records(out, sid)
    if os.path.lexists(judged):
        rec, _ = read_json(judged)
        verdict = rec.get("verdict") if isinstance(rec, dict) else None
        raise DrillRefused(f"{sid}: already judged {verdict if verdict in ('PASS', 'FAIL') else '(unreadable record)'}; "
                           f"run a new drill")
    if os.path.lexists(judging):
        raise DrillRefused(f"{sid} was being judged; run a new drill")
    rec, err = read_json(begin)
    if err or not isinstance(rec, dict) or rec.get("kind") != "live_begin" or rec.get("slice_id") != sid \
            or rec.get("root") != str(root):
        raise DrillRefused(f"no usable begin record for {sid} ({err or 'missing or foreign'})")
    if not _flat(rec):
        raise DrillRefused(f"no usable begin record for {sid} (nested too deep)")
    return rec


def _begin_id(rec: dict) -> str | None:
    """The identity of a begin record, which its flipped record repeats; None when it has none."""
    v = rec.get("id")
    return v if isinstance(v, str) and re.fullmatch(r"[0-9a-f]{32}", v) else None


def _flip_record(root: Path, sid: str, begin_id: str, at: str) -> dict:
    return {"kind": "live_flipped", "slice_id": sid, "root": str(root), "begin_id": begin_id, "at": at}


def _flipped_at(root: Path, sid: str, path: Path, begin_id: str | None) -> str | None:
    """The time of the flipped record of this very begin; None when it is absent, damaged or of another drill."""
    rec, _ = read_json(path)
    at = rec.get("at") if isinstance(rec, dict) else None
    try:
        whole = begin_id is not None and datetime.strptime(at, UTC).strftime(UTC) == at
    except (TypeError, ValueError):
        return None
    return at if whole and rec == _flip_record(root, sid, begin_id, at) else None


def live_flipped(root: Path | str, sid: str) -> dict:
    """K260-3 flipped, between the flip and the end: the proof that the switch was off while the drilled slice was still
    open, without which no end says PASS. Written once; a refusal writes nothing and can be tried again. Accepted limit:
    the switch may go on and off again between the calls; end proves only that it is off at the end."""
    root = _real(root)
    out = _out(root, sid)
    with _locked(root):
        begin_id, path = _begin_id(_begun(root, sid, out)), out / f"{sid}.flipped.json"
        if begin_id is None:
            raise DrillRefused(f"no usable begin record for {sid} (it has no id)")
        if os.path.lexists(path):
            raise DrillRefused(f"{path.name} exists and is never written again")
        why = table.not_open(live_snap(root)[0], sid)
        if why:
            raise DrillRefused(f"no proof that the switch is off while {sid} is open, nothing written: {why}")
        rec = _flip_record(root, sid, begin_id, _utc())
        _publish(root, sid, path, rec, new=True)
        return rec


def live_end(root: Path | str, sid: str) -> dict:
    """K260-3 end: classify every begin-baseline slice and the drilled one, combine by overall. PASS needs the flipped
    record of this begin too (live_flipped); without it the end is NOT_YET, unless a FAIL fact stands. One begin, one
    verdict: the begin record is reserved (<sid>.judging.json) before anything is read. NOT_YET gives it its name
    back; PASS or FAIL makes it <sid>.judged.json, and every later end refuses. The receipt
    build/n6/fallback_drill.json is written after that, only on PASS. An older receipt is moved to
    drill_live/<sid>.superseded.json before the judging: a FAIL takes its place, NOT_YET puts it back. Known limit: on a
    FAIL that receipt can be there although the judged record could not be written; phase exit rejects its kind."""
    root = _real(root)
    out = _out(root, sid)
    with _locked(root):
        return _end(root, sid, out)


def _move(src: Path, dst: Path) -> None:
    for left in reversed(range(20)):
        try:
            os.replace(src, dst)
            return
        except PermissionError:  # Windows refuses the rename while a reader still has the file open
            if not left:
                raise
        time.sleep(0.05)


def _retire(root: Path, sid: str, receipt: Path, old: Path) -> bool:
    """Move an older receipt aside before the judging, so no judged FAIL ever stands beside an older PASS. Known limit:
    on POSIX the move does nothing when somebody made the two names hard links of one file."""
    _out(root, sid)
    try:
        try:
            os.lstat(receipt)
        except FileNotFoundError:
            return False
        _move(receipt, old)
    except OSError as e:
        raise DrillRefused(f"the older receipt {receipt} cannot be moved aside, nothing was judged: {e}") from None
    return True


def _end(root: Path, sid: str, out: Path) -> dict:
    begin, judging, judged, flipped = _records(out, sid)
    rec = _begun(root, sid, out)
    before = rec.get("before")
    receipt, old_receipt = root / "build" / "n6" / "fallback_drill.json", out / f"{sid}.superseded.json"
    retired = False

    def undo(reopen: bool = True) -> list:
        """Give the older receipt its name back, and with reopen the begin record too; each is tried."""
        moves = [(old_receipt, receipt, f"there is no receipt now: {old_receipt} could not be put back as {receipt}, "
                  f"rename it by hand before the next --end, not after it")] if retired else []
        if reopen:
            moves.append((judging, begin, f"{judging} could not be put back as {begin.name}: this drill is over, run a "
                                          f"new drill"))
        failed = []
        for src, dst, what in moves:
            try:
                _out(root, sid)
                _move(src, dst)
            except (OSError, DrillRefused) as e:
                failed.append(f"{what}: {e}")
        return failed

    try:  # one begin, one verdict: reserved before anything is looked at, so no state is judged twice
        _out(root, sid)
        _move(begin, judging)
    except OSError as e:
        raise DrillRefused(f"{begin} cannot be reserved as {judging.name}, nothing was judged: {e}") from None
    # a crash from here on leaves the judging name, and after the next step no receipt: the safe side
    try:
        retired = _retire(root, sid, receipt, old_receipt)
    except DrillRefused as e:
        raise DrillRefused("; ".join([str(e), *undo()])) from None
    after, backlog, _ = live_snap(root)
    _out(root, sid)
    known = table._snap_ok(before)  # a malformed one is DT21 for any slice
    ids = {sid}
    if known:
        base, old = before["deps"] or {}, before["lanes"] or {}
        ids |= {*base, *(after["deps"] or {}), *_named(before), *_named(after)}
        ids |= {k for k, ln in (after["lanes"] or {}).items() if k not in old or (k not in base and ln["id"] != old[k]["id"])}
    rows = table.classify_all(before, after, sorted(ids), sid)
    found = [table.outcomes(ids) for ids in rows.values()]
    verdict = table.overall(o for f in found for o in f)
    if verdict != "FAIL" and backlog is not None and "backlog.json" not in after["unreadable"]:
        auto_ids = _auto_ids(root)
        clash = _row_clash(sid, before if known else {"deps": None, "lanes": None}, backlog, auto_ids)
        if clash:  # a second row can go away again, so the begin record stays reserved
            raise DrillRefused("; ".join([f"nothing was judged, and this drill is over, run a new drill: {clash}",
                                          *undo(reopen=False)]))
        if auto_ids is None:  # proves nothing: this begin record can be judged later
            raise DrillRefused("; ".join([f"nothing was judged: {AUTO_UNREAD}", *undo()]))
    flipped_at = _flipped_at(root, sid, flipped, _begin_id(rec))
    if verdict == "PASS" and flipped_at is None:
        verdict = "NOT_YET"
    counted = verdict in ("PASS", "FAIL")  # NOT_YET proves nothing: no count
    lost, doubled = (sum(k in f for f in found) if counted else None for k in ("lost", "doubled"))
    body = {"kind": "live", "root": str(root), "slice_id": sid, "lost": lost, "doubled": doubled, "rows": rows,
            "before": before, "after": after,
            "receipt_id": before["lanes"][sid]["id"] if verdict == "PASS" else None}
    if verdict == "PASS":
        body["flipped_at"] = flipped_at
    elif verdict == "NOT_YET" and flipped_at is None:
        body["reason"] = "no proof that the switch was off while the slice was open"
    ended = {**body, "kind": "live_failed" if verdict == "FAIL" else "live_not_yet", "verdict": verdict}
    close = {"kind": "live_judged", "verdict": verdict,
             **{k: body[k] for k in ("root", "slice_id", "lost", "doubled", "rows")}}
    writes = {"PASS": [(judged, close), (receipt, body)],
              "FAIL": [(judged, close), *([(receipt, ended)] if retired else []), (out / f"{sid}.failed.json", ended)],
              "NOT_YET": [(out / f"{sid}.not_yet.json", ended)]}[verdict]
    failures = undo() if verdict == "NOT_YET" else []
    for path, obj in writes:  # the judged record first; a FAIL's other writes are tried whatever happens to one
        try:
            _publish(root, sid, path, obj)
        except (OSError, DrillRefused) as e:
            if verdict == "PASS":
                raise DrillRefused(f"judged PASS, but {path} could not be written, so there is no receipt; run a new "
                                   f"drill{f' (the older one is {old_receipt})' if retired else ''}: {e}") from None
            failures.append(f"judged {verdict}, but {path} could not be written: {e}")
    if os.path.lexists(judged):  # either name closes the drill, so a leftover costs nothing
        with contextlib.suppress(OSError):
            os.unlink(judging)
    for line in failures:
        _say(line, sys.stderr)
    return {**body, "verdict": verdict}


def _say(text: str, to) -> None:
    """Print to stdout or stderr. The exit code tells the verdict too, so a closed pipe is no error and no traceback."""
    try:
        print(text, file=to, flush=True)
    except OSError:  # Windows reports a closed pipe as EINVAL too; the exit flushes again, so the stream goes to devnull
        with contextlib.suppress(OSError):
            own = to.fileno()  # first: a stream without a handle leaves nothing open
            null = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(null, own)
            finally:
                if null != own:  # the same number when the stream's own handle was closed: devnull then stays in it
                    os.close(null)


def main(argv=(), root: Path | str = ROOT) -> int:
    ap = argparse.ArgumentParser(description="N6 fallback drill: the temp rehearsal, or --live begin/flipped/end (K260-3)")
    ap.add_argument("--live", action="store_true")
    ap.add_argument("--slice")
    when = ap.add_mutually_exclusive_group()
    when.add_argument("--begin", action="store_true")
    when.add_argument("--flipped", action="store_true")
    when.add_argument("--end", action="store_true")
    args = ap.parse_args(list(argv))
    if not args.live:
        if args.slice or args.begin or args.flipped or args.end:
            ap.error("--slice, --begin, --flipped and --end need --live")
        return _rehearse()
    if not args.slice or not (args.begin or args.flipped or args.end):
        ap.error("--live needs --slice <id> and --begin, --flipped or --end")
    try:
        rec = (live_begin if args.begin else live_flipped if args.flipped else live_end)(root, args.slice)
    except (DrillRefused, OSError) as e:
        _say(f"REFUSED: {e}", sys.stderr)
        return 2
    _say(json.dumps(rec, indent=1), sys.stdout)
    return 0 if not args.end or rec["verdict"] == "PASS" else 1


def _rehearse() -> int:
    for mode in (Drill.run, Drill.stop):
        root, token = make_root()
        try:
            _say(json.dumps(mode(Drill(root, token)), indent=1), sys.stdout)
        finally:
            cleanup(root, token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
