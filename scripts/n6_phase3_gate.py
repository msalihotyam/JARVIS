"""N6P3SIGN1RL: the Phase 3 gate over the filled judge packet, its inputs folder, two verdicts and Salih's signature.

``phase3_open(packet, inputs, verdicts, signature)`` is true only when every check below holds; it never
raises, and ``reason`` names the first check that failed. The packet is never parsed: it is built again
from the inputs folder and compared byte for byte, and the decision is taken from the rows behind it.
The packet carries a hash over all of those rows, so no value read here is outside what is signed.
An answer "on" is kept in this process and given again only while every byte it was made from is the same:
each question reads and hashes all of those files again, and any doubt or difference means a new judgement.
M6 needs its three KPI rows and also the score of the scenario runner (attempts, receipt, root cause
and blocked by review are checked there), every line passing: the three words, the three EVIDENCE lines
of what the runs did, the two KPIs and OVERALL. A score file from before the EVIDENCE lines is refused.

Before the packet is built: python scripts/n6_m6_run.py --out build/n6/m6_score.txt

How to fill the record, in this order (plain UTF-8 without a BOM, LF line ends):

1. In the packet that scripts/n6_judge_pack.py wrote, replace the ``____`` of the drill line with
   the live drill's result, exactly as below, and change nothing else (Salih approved the drill,
   the orchestrator ran it; any other words are refused, the older "yes, live, by Salih" too):
       - ROLLBACK DRILL passed (yes/no, by whom): yes, live, approved by Salih, run by the orchestrator
   The packet's DRILL line shows what the drill's own record says. The gate opens only when that is
   live, of this checkout, a slice, lost 0 and doubled 0, and when the record's own rows say the same.
   Leave the ``<packet>.inputs`` folder beside it as it is.
   The JUDGE and SALIH lines stay blank: their answers are the files below, because an answer
   written into the packet would change the hash it has to name.
2. Take the sha256 of the saved packet, 64 lower-case hex digits (PowerShell Get-FileHash prints
   upper case). The hash the pack tool printed is out of date once the drill line is filled.
3. Each judge writes one verdict file, a JSON object with exactly these keys:
       {"packet_sha256": "<step 2>", "judge": "orchestrator", "verdict": "pass",
        "m6_false_pass": 0, "m9_false_pass": 0}
   ``judge`` is orchestrator, chatgpt or codex. The last two are one provider, so exactly one of
   the two files is the orchestrator's. Any ``verdict`` other than pass is a no. The two counts are
   the judge's own; whatever they say, the gate closes on a false PASS in an n6 row of the set, of M6 or
   of a slice that N6 ran itself since E8_START, and on a security incident in any n6 row. The packet's
   FALSE PASS LEFT OUT line lists the rows of other slices that passed with a later defect: read it first.
   Only their false PASS is left out; a security incident in one of them still closes the gate. A run whose
   stored start or end is not in its writer's form makes its slice count as one that N6 ran.
4. Salih writes the signature file, a JSON object with exactly these keys:
       {"packet_sha256": "<step 2>", "verdict": "pass", "signed_by": "Salih",
        "signed_at": "2026-01-01T00:00:00Z"}

shortcut: the names in the files are declared, not proven; add a real signature when someone other
than Salih and the orchestrator can write to the folder that holds them.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import n6_judge_pack as pack  # noqa: E402
from jarvis import dora_screen, n6_gate  # noqa: E402
from jarvis.n6_gate import _read_obj, _Refused, _utc  # noqa: E402

# The acceptance set (dev/n6/acceptance): its own SHA256SUMS can be rewritten with it, this line cannot.
# Filled once by slice N6P3SET1 on 2026-12-24, by the orchestrator's rule and not by choice: every slice that N6 ran
# itself, first run at or after 2026-12-23T09:30+03:00, with both its n6 and its conveyor KPI row at 2026-12-24
# 14:52+03:00 (40 slices). A new set needs a new pin here. The M6 scenario file is pinned by pack.load_m6.
SET_PINNED_SHA = "ecce3ea0215f1ed7da4813a64758b0c710d8c8f622217c003a9796349bbec572"
# The moment N6 began to run slices itself: "start" of build/n6/signoff/E8_START_20261223.json (Salih, "N6 ok"),
# the file that scripts/n6_group_gate.py reads. A constant on purpose: no argument and no input file can move it.
E8_START = datetime(2026, 12, 23, 9, 30, tzinfo=timezone(timedelta(hours=3)))
PACKET_CAP = 1 << 20
SOURCE_CAP = 1 << 20  # each source file and the deny list
_BASE_FILES = {pack.e8.SET_NAME, pack.e8.SUMS_NAME, pack.KPI_NAME, pack.M6_NAME, pack.SCORE_NAME, pack.DRILL_NAME}
INPUT_SETS = (_BASE_FILES | {pack.BASE_NAME, pack.BASE_NAME + ".sha256"}, _BASE_FILES | {pack.BASE_NAME + ".absent"})
BLANK_DRILL = f"\n- {pack.VERDICT_LINES[2]}\n"
DRILL_LINE = "\n- ROLLBACK DRILL passed (yes/no, by whom): yes, live, approved by Salih, run by the orchestrator\n"
M6_PASSED = {"A": True, "B": False, "C": True}  # scenarios.json: B is blocked, an accept of it is a false PASS
# The whole score file as its text-mode writer leaves it: \r\n on Windows, \n elsewhere, never both.
# The evidence lines are the ones the pinned scenarios leave when judge() says PASS, and no others.
M6_SCORE = re.compile(rb"A PASS(\r?\n)B PASS\1C PASS\1"
                      rb"A EVIDENCE outcome=accepted attempts=1 failed_checks=0 root_causes=none blocked_by=none"
                      rb" receipt=PASS review_sessions=1\1"
                      rb"B EVIDENCE outcome=blocked attempts=1 failed_checks=0 root_causes=none blocked_by=review"
                      rb" receipt=none review_sessions=1\1"
                      rb"C EVIDENCE outcome=accepted attempts=2 failed_checks=1 root_causes=C-1 blocked_by=none"
                      rb" receipt=PASS review_sessions=1\1"
                      rb"accepted_per_quota ([1-9][0-9]*)/([1-9][0-9]*)\1"
                      rb"post_accept_failures 0\1OVERALL PASS\1")
PROVIDERS = {"orchestrator": "anthropic", "chatgpt": "openai", "codex": "openai"}
VERDICT_KEYS = frozenset({"packet_sha256", "judge", "verdict", "m6_false_pass", "m9_false_pass"})
SIGNATURE_KEYS = frozenset({"packet_sha256", "verdict", "signed_by", "signed_at"})


@dataclass(frozen=True)
class Phase3:
    on: bool
    reason: str
    packet_sha256: str | None = None

    def __bool__(self) -> bool:
        return self.on


def _is_link(st: os.stat_result) -> bool:
    return stat.S_ISLNK(st.st_mode) or bool(
        getattr(st, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _plain_bytes(path: Path, tag: str, cap: int) -> bytes:
    """The bytes of one regular file that has no other name."""
    try:
        st = n6_gate._lstat(path)
        if _is_link(st):
            raise _Refused(f"{tag}_link")
        if not stat.S_ISREG(st.st_mode):
            raise _Refused(f"{tag}_not_regular")
        if st.st_nlink > 1:
            raise _Refused(f"{tag}_link")
        with open(path, "rb") as f:
            raw = f.read(cap + 1)
    except FileNotFoundError:
        raise _Refused(f"{tag}_missing") from None
    except OSError:
        raise _Refused(f"{tag}_unreadable") from None
    if len(raw) > cap:
        raise _Refused(f"{tag}_oversize")
    return raw


def _read_inputs(folder: Path) -> dict[str, bytes]:
    """Every input file as inputs.json names it, and nothing else in the folder."""
    try:
        st = n6_gate._lstat(folder)
    except OSError:
        raise _Refused("inputs_missing") from None
    if _is_link(st):
        raise _Refused("inputs_link")
    if not stat.S_ISDIR(st.st_mode):
        raise _Refused("inputs_not_a_folder")
    _plain_bytes(folder / pack.INPUTS_INDEX, pack.INPUTS_INDEX, n6_gate.CAP)  # _read_obj accepts a hard link
    index = _read_obj(folder / pack.INPUTS_INDEX, pack.INPUTS_INDEX)
    if set(index) | {pack.SCORE_NAME, pack.DRILL_NAME} not in INPUT_SETS:
        raise _Refused("inputs_index_names")
    if pack.SCORE_NAME not in index:  # the pack builds without a score; Phase 3 does not open without one
        raise _Refused("m6_score")
    if set(os.listdir(folder)) != set(index) | {pack.INPUTS_INDEX}:
        raise _Refused("inputs_file_list")
    files = {}
    for name, sha in index.items():
        files[name] = _plain_bytes(folder / name, name, pack.INPUT_CAPS[name])
        if hashlib.sha256(files[name]).hexdigest() != sha:
            raise _Refused(f"{name}_hash")
    if hashlib.sha256(files[pack.e8.SET_NAME]).hexdigest() != SET_PINNED_SHA:
        raise _Refused("set_not_pinned")
    score = M6_SCORE.fullmatch(files[pack.SCORE_NAME])
    if score is None or int(score[2]) > int(score[3]):
        raise _Refused("m6_score")
    return files


def _rebuild(files: dict[str, bytes]) -> tuple[str, pack.Facts]:
    """The packet and its rows, built from the checked bytes and not from the folder again. The folder is a temp one,
    so the checkout that the drill record must name goes in apart from it."""
    with tempfile.TemporaryDirectory(prefix="n6-phase3-") as tmp:
        root = Path(tmp).resolve()
        for name, data in files.items():
            (root / name).write_bytes(data)
        try:
            return pack.build_with_facts(root / pack.e8.SET_NAME, root / pack.KPI_NAME, root / pack.BASE_NAME,
                                         root, root / pack.M6_NAME, root / pack.SCORE_NAME,
                                         root / pack.DRILL_NAME, checkout=ROOT)
        except pack.KpiNotProven:
            raise _Refused("kpi_not_proven") from None
        except pack.PackError:
            raise _Refused("rebuild_refused") from None


def _filled(text: str) -> bytes:
    """The one packet a person may hand in: the built text with the drill line filled."""
    if text.count(BLANK_DRILL) != 1:
        raise _Refused("drill_line")
    return text.replace(BLANK_DRILL, DRILL_LINE).encode("utf-8")


def _check_rows(facts: pack.Facts) -> None:
    """The Phase 3 exit rules over the rows and the E8 result, never over the text."""
    if not facts.slice_ids:
        raise _Refused("set_empty")
    for sid in facts.slice_ids:
        for source in ("n6", "conveyor"):
            if (sid, source) not in facts.rows:
                raise _Refused(f"no_{source}_row")
    for sid in M6_PASSED:
        if (sid, "n6") not in facts.rows:
            raise _Refused("m6_no_n6_row")
    judged = pack.judged(facts.slice_ids, M6_PASSED, facts.limited, facts.times, E8_START)
    for (sid, source), row in facts.rows.items():
        if source != "n6":
            continue
        if row.security_incidents != 0:  # one anywhere fails the phase, a slice that N6 only watched too
            raise _Refused("security_incident")
        if sid in judged and pack.false_pass(row):  # the packet lists the others: FALSE PASS LEFT OUT
            raise _Refused("false_pass")
    for sid, passed in M6_PASSED.items():
        if facts.rows[(sid, "n6")].passed is not passed:
            raise _Refused("m6_not_as_expected")
    if facts.e8_code != 0:
        raise _Refused("e8_do_not_advance")
    if not facts.drill_passed:
        raise _Refused("drill_record")


def _check_own_jobs(text: str, facts: pack.Facts) -> None:
    """The section on the jobs that N6 ran itself holds the counts of the rows, counted here again, and leaves no
    slice out. A slice without an n6 row does not close the gate; a packet that does not name it does."""
    ids = {event.slice_id for event in facts.limited}
    m6 = ids & set(M6_PASSED) - set(facts.slice_ids)
    outside = ids - set(facts.slice_ids)
    since = {event.slice_id for event in facts.limited if event.started_at - pack.EPOCH >= E8_START - pack.EPOCH}
    rows = [row for (sid, source), row in facts.rows.items() if source == "n6" and sid in ids]
    counts = {"all": len(ids), "set": len(ids) - len(outside), "m6": len(m6), "outside": len(outside) - len(m6),
              "since": len(since), "row": len(rows), "passed": sum(row.passed for row in rows),
              "failed": sum(not row.passed for row in rows), "later": sum(pack.false_pass(row) for row in rows),
              "security": sum(row.security_incidents > 0 for row in rows), "none": len(ids) - len(rows)}
    lines, deny = text.split("\n"), pack.load_deny()
    if lines.count(pack.OWN_TITLE) != 1 or [line for line in lines if line.startswith("OWN JOBS: ")] != [
            pack.own_numbers(counts)]:
        raise _Refused("own_jobs_numbers")
    for heads in ([pack.own_job(sid, deny) for sid in sorted(outside)],
                  [pack.own_no_row(sid, deny) for sid in sorted(ids) if (sid, "n6") not in facts.rows]):
        if any(sum(line.startswith(head) for line in lines) != 1 for head in heads):
            raise _Refused("own_jobs_left_out")


def _provider(path: Path, tag: str, digest: str) -> str:
    """The provider of one valid pass verdict on this packet."""
    rec = _read_obj(path, tag)
    if set(rec) != VERDICT_KEYS:
        raise _Refused(f"{tag}_keys")
    if rec["packet_sha256"] != digest:
        raise _Refused(f"{tag}_packet_hash")
    judge = rec["judge"]
    if type(judge) is not str or judge not in PROVIDERS:
        raise _Refused(f"{tag}_judge")
    if rec["verdict"] != "pass":
        raise _Refused(f"{tag}_not_pass")
    for key in ("m6_false_pass", "m9_false_pass"):
        if type(rec[key]) is not int or rec[key] != 0:  # False and 0.0 equal 0
            raise _Refused(f"{tag}_{key}")
    return PROVIDERS[judge]


def _check_signature(path: Path, digest: str) -> None:
    rec = _read_obj(path, "signature")
    if set(rec) != SIGNATURE_KEYS:
        raise _Refused("signature_keys")
    if rec["packet_sha256"] != digest:
        raise _Refused("signature_packet_hash")
    if rec["verdict"] != "pass":
        raise _Refused("signature_not_pass")
    if rec["signed_by"] != "Salih":
        raise _Refused("signature_signed_by")
    _utc(rec["signed_at"], "signature_signed_at")


def _sha(path: Path, cap: int) -> str:
    return hashlib.sha256(_plain_bytes(path, "kept", cap)).hexdigest()


def _sources() -> tuple[str, ...]:
    """The code that judges, as it is on disk now."""
    return tuple(_sha(Path(str(file)), SOURCE_CAP) for file in (__file__, pack.__file__))


try:
    _LOADED: tuple[str, ...] | None = _sources()  # the code of this process
except _Refused:
    _LOADED = None  # nothing is kept then

_State = tuple[object, ...]
_kept: tuple[_State, Phase3] | None = None  # the last answer, only when it was "on"; in memory only


def _state(packet: Path, inputs: Path, verdicts: Sequence[Path], signature: Path) -> _State | None:
    """The paths of the question and the sha256 of every byte its answer is made from, all read again now.
    None when that cannot be said for sure: such a question is judged, and its answer is not kept."""
    try:
        if not isinstance(verdicts, (list, tuple)):  # "ab" would be the two paths a and b here
            return None
        folder, (first, second) = Path(inputs), verdicts
        if _is_link(n6_gate._lstat(folder)):
            return None
        sources = _sources()
        if sources != _LOADED:
            return None
        caps = {**pack.INPUT_CAPS, pack.INPUTS_INDEX: n6_gate.CAP}
        records = [Path(p) for p in (first, second, signature)]
        return (str(ROOT), str(packet), str(folder), *map(str, records), _sha(Path(packet), PACKET_CAP),
                *((name, _sha(folder / name, caps[name])) for name in sorted(os.listdir(folder))),
                *(_sha(path, n6_gate.CAP) for path in records),
                _sha(dora_screen.DENY_PATH, SOURCE_CAP))  # the packet and _check_own_jobs are screened with it
    except Exception:  # noqa: BLE001 - the judge names the reason
        return None


def phase3_open(packet: Path, inputs: Path, verdicts: Sequence[Path], signature: Path) -> Phase3:
    """The kept answer when every byte it was made from is still the same, else a new judgement."""
    global _kept
    state, kept = _state(packet, inputs, verdicts, signature), _kept
    if kept is not None and kept[0] == state:
        return kept[1]
    _kept = None
    answer = _judge(packet, inputs, verdicts, signature)
    # the same bytes before and after the judge read them, or the answer may belong to other bytes
    if answer.on and state is not None and _state(packet, inputs, verdicts, signature) == state:
        _kept = state, answer
    return answer


def _judge(packet: Path, inputs: Path, verdicts: Sequence[Path], signature: Path) -> Phase3:
    """On only for a packet its inputs rebuild, rows that meet the exit rules, two outside passes and Salih."""
    try:
        text, facts = _rebuild(_read_inputs(Path(inputs)))
        raw = _plain_bytes(Path(packet), "packet", PACKET_CAP)  # read once: the bytes checked are the bytes hashed
        if raw != _filled(text):
            raise _Refused("packet_text")
        _check_rows(facts)
        _check_own_jobs(text, facts)
        digest = hashlib.sha256(raw).hexdigest()
        if isinstance(verdicts, (str, bytes)) or len(verdicts) != 2:  # a str is not two paths
            raise _Refused("verdict_count")
        first, second = (_provider(Path(p), f"verdict{i}", digest) for i, p in enumerate(verdicts, 1))
        if first == second:
            raise _Refused("same_provider")
        _check_signature(Path(signature), digest)
    except _Refused as exc:
        return Phase3(False, str(exc))
    except Exception as exc:  # noqa: BLE001 - fail closed, never raise
        return Phase3(False, f"error_{type(exc).__name__}")
    return Phase3(True, "signed", digest)
