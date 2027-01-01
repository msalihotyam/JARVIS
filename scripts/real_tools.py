"""REALSEAM1: does the real program still answer in the shape JARVIS reads?

Every test talks to a made-up program, so a renamed setting of Codex or an
answer in plain text shows up first in a live job. This script asks the real
programs, with one fixed trial text and nothing else:

  python scripts/real_tools.py --run --root C:\\Some\\Folder [--only plan]
  python scripts/real_tools.py --status     (calls only "claude/codex --version")
  python scripts/real_tools.py --record     (good answers -> tests/fixtures/real_tools)

``SEAMS`` is the one table. A row uses the product's own builder of the
command and the prompt and the product's own reader; nothing is copied here.
Exit code: 0 all good (or none stale), 1 something is not, 2 refused to start.
"""

from __future__ import annotations

import argparse
import contextlib
import difflib
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from jarvis import (  # noqa: E402
    app_home, brain_runtime, clarify, codex, work_checks, work_intake, work_live_ports,
    work_plan_model, work_planner, work_proc, work_review,
)
from jarvis.connectors.claude_code import PROHIBITED_BILLING_ENV_VARS  # noqa: E402
from jarvis.work_plan import Refusal  # noqa: E402
from jarvis.workers.base import AgentProfile  # noqa: E402
from jarvis.workers.claude import WRITER_TOOLS, ClaudeWriterWorker, scrubbed_env  # noqa: E402
from jarvis.workers.codex_review import CodexReviewWorker  # noqa: E402

OK = "ok"
MAX_RAW = 20_000  # characters of one raw answer that are kept
PLAIN_ROUNDS = 4  # times the JSON escapes of an answer are turned into what they stand for
MAX_FILE = 2 * 1024 * 1024  # bytes of a record or a fixture that are read
MAX_AGE_S = 36 * 3600
MAX_TIME = 4_102_444_800.0  # 1 January 2100: every time below it can be shown as a date (Windows ends at 3000)
MAX_GIT_FILE = 4096  # bytes of a .git file that are read
VERSION_LIMIT_S = 30.0
POLL_S = 0.5
LOCK_TRIES, LOCK_GAP_S = 40, 0.05  # another writer holds the record only for one short read and write
PAID_KEYS = tuple(PROHIBITED_BILLING_ENV_VARS) + tuple(codex.CODEX_PROHIBITED_ENV_VARS)

# --- the fixed trial text: the only thing that is ever sent -----------------
WISH = "Bir metindeki kelimeleri sayan küçük bir Python fonksiyonu yapmak istiyorum; deneme için."
VALUES: dict[str, Any] = {
    "goal": "Bir metindeki kelimeleri sayan say(metin) fonksiyonu; deneme için.",
    "users": "Yalnız ben.",
    "platform": "Windows, Python 3, yalnız standart kütüphane.",
    "target_location": "C:\\JDeneme\\kelime-sayaci",
    "definition_of_done": "kelime_say.py içinde say(metin) çalışır ve tests/test_kelime_say.py unittest ile "
                          "geçer. Büyük küçük harf ayrılmaz, noktalama sayılmaz.",
    "constraints": "Tek modül (kelime_say.py) ve tek test dosyası (tests/test_kelime_say.py). Tek parçada yapılsın.",
    "out_of_scope": "Komut satırı, dosyadan okuma, internet ve pencere yok.",
    "data_sensitivity": "Kişisel ya da gizli veri yok.",
    "outgoing_or_money": False,
    "acceptance_examples": [
        {"text": "say(\"Elma, elma!\") sonucu {\"elma\": 2} olur", "check": "unittest", "manual": False},
        {"text": "say(\"\") sonucu {} olur", "check": "unittest", "manual": False}],
}
QUESTIONS = (
    "Bu fonksiyonu hangi amaçla kullanacaksın; kelime sayımı neye hizmet edecek?",
    "Bunu kim kullanacak: sadece sen mi, başkaları da mı?",
    "Hangi işletim sistemi ve Python sürümünde çalışmalı?",
    "Proje hangi klasörde oluşturulsun?",
    "Büyük/küçük harf ve noktalama nasıl ele alınsın; örneğin \"Elma, elma!\" için hangi sözlük dönmeli?",
    "Uyulması gereken bir kısıt var mı, örneğin yalnızca standart kütüphane kullanılması?",
    "Özellikle yapılmasını istemediğin bir şey var mı, örneğin komut satırı arayüzü veya dosyadan okuma?",
    "Sayılacak metinlerde kişisel veya gizli veri olacak mı?",
    "Proje dışarıya veri gönderecek ya da para harcayacak mı?",
)
PLAIN = (
    "1. Deneme için; bir metinde hangi kelimenin kaç kez geçtiğini görmek istiyorum.\n2. Yalnız ben.\n"
    "3. Windows, bilgisayardaki Python sürümü.\n4. C:\\JDeneme\\kelime-sayaci\n"
    "5. Büyük küçük harf ayrılmasın, noktalama sayılmasın. \"Elma, elma!\" için {\"elma\": 2} dönmeli. "
    "Boş metin için boş sözlük dönmeli.\n"
    "6. Yalnız standart kütüphane. Tek modül (kelime_say.py) ve tek test dosyası (tests/test_kelime_say.py), "
    "test unittest ile. Tek parçada yapılsın.\n7. Komut satırı, dosyadan okuma, internet ve pencere olmasın.\n"
    "8. Hayır.\n9. Hayır."
)
CHECK = ("python", "-m", "unittest", "tests.test_kelime_say")
FILES = {
    "kelime_say.py": (
        "import re\nfrom collections import Counter\n\n\ndef say(metin):\n"
        "    return dict(Counter(re.findall(r\"\\w+\", metin.lower())))\n"),
    "tests/test_kelime_say.py": (
        "import unittest\n\nfrom kelime_say import say\n\n\nclass SayTests(unittest.TestCase):\n"
        "    def test_elma(self):\n        self.assertEqual(say(\"Elma, elma!\"), {\"elma\": 2})\n\n"
        "    def test_bos(self):\n        self.assertEqual(say(\"\"), {})\n"),
}
TARGETS = tuple(FILES)


def _brief(**changed: Any) -> clarify.ProjectBrief:
    return clarify.fill_brief(clarify.ProjectBrief(), {**VALUES, **changed})


def _texts() -> tuple[str, str, str]:
    """(brief, spec, writer task), made by the product's own builders."""
    brief = clarify.render_readback(_brief())
    ports: Any = SimpleNamespace(_fixed=SimpleNamespace(plan=SimpleNamespace(goal=VALUES["goal"]), brief=brief))
    ports._spec = lambda *given: work_live_ports.LivePorts._spec(ports, *given)
    part: Any = SimpleNamespace(goal="kelime_say.py with say(metin) and its unit test", targets=TARGETS)
    return brief, ports._spec(part, (CHECK,), ()), work_live_ports.LivePorts._task(ports, part, (CHECK,), None, ())


def word(code: object, otherwise: str = "unknown") -> str:
    """A closed refusal word, never free text."""
    return code if type(code) is str and re.fullmatch(r"[a-z][a-z0-9_]{0,39}", code) else otherwise


# --- one trial --------------------------------------------------------------
class Tap:
    """The product's runner, with the last raw answer remembered."""

    def __init__(self, inner: Any) -> None:
        self._inner, self.raw = inner, ""

    def start(self, argv: list[str], cwd: str, env: dict[str, str], stdin: str, verify_cwd: Any) -> object:
        return self._inner.start(argv, cwd, env, stdin, verify_cwd)

    def poll(self, handle: Any) -> int | None:
        return self._inner.poll(handle)

    def kill(self, handle: Any) -> None:
        self._inner.kill(handle)

    def output(self, handle: Any) -> str:
        self.raw = self._inner.output(handle)
        return self.raw


@dataclass
class Trial:
    folder: Path
    tap: Tap
    command: str | None
    limit_s: float
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = lambda: time.time()  # the wall clock, looked up at each call


def _propose(trial: Trial, kind: str, context: dict[str, Any]) -> Any:
    return work_plan_model.propose(kind, context, runner=trial.tap, command=cast(str, trial.command),
                                   timeout_s=trial.limit_s, clock=trial.clock, sleep=trial.sleep)


def _questions(trial: Trial) -> str:
    empty = clarify.ProjectBrief()
    got = _propose(trial, "questions", {
        "round": 1, "text": WISH, "state": clarify.state_to_dict(clarify.ClarifyState(empty)),
        "empty": list(clarify.empty_slots(empty))})
    if isinstance(got, Refusal):
        return word(got.code)
    try:
        clarify.question_set(1, got, empty)
    except ValueError:
        return "questions_refused"
    return OK


def _answers(trial: Trial) -> str:
    asked = clarify.ClarifyState(clarify.ProjectBrief(), 1, QUESTIONS)
    got = _propose(trial, "answers", {
        "text": PLAIN, "state": clarify.state_to_dict(asked), "empty": list(clarify.empty_slots(asked.brief))})
    if isinstance(got, Refusal):
        return word(got.code)
    try:
        brief = clarify.fill_brief(asked.brief, got)
    except ValueError:
        return "answers_refused"
    return "brief_incomplete" if clarify.empty_slots(brief) else OK


def _plan(trial: Trial) -> str:
    # The folder of the plan is one that is not there yet, below this trial's own.
    brief = _brief(target_location=str(trial.folder / "kelime-sayaci"))
    root, facts = work_planner.brief_facts(brief, large_forced=False)
    words: list[str] = []

    def ask(context: dict[str, Any]) -> Any:
        if words:  # one real call is the look; why the product would ask again is the answer
            told = context.get("refusals")
            if words[-1] == OK and isinstance(told, list) and told and isinstance(told[0], dict):
                words.append(word(told[0].get("code")))
            return Refusal("asked_once", "")
        got = work_plan_model.plan_model(context, runner=trial.tap, command=cast(str, trial.command),
                                         timeout_s=trial.limit_s, clock=trial.clock, sleep=trial.sleep,
                                         now=trial.now)
        words.append(word(got.code) if isinstance(got, Refusal) else OK)
        return got

    made = work_planner.plan_project(brief, root, facts, ask)
    if not isinstance(made, work_planner.Planned):
        return words[-1] if words and words[-1] != OK else "plan_refused"
    # The planner has no clock: the end time is judged by the product's intake, after the answer.
    late = work_intake._wrong_end(made.plan, datetime.fromtimestamp(trial.now(), timezone.utc))
    if late is not None:
        return word(late.code)
    return OK if made.size == "small" else "plan_not_small"


def _finish(trial: Trial, worker: Any, run: str) -> Any:
    """The collected result, or None when the time ran out (then it is stopped)."""
    until = trial.clock() + trial.limit_s
    try:
        while worker.status(run) == "running":
            if trial.clock() >= until:
                return None
            trial.sleep(POLL_S)
        return worker.collect(run)
    finally:
        if worker.status(run) == "running":
            worker.stop(run)


def _writer(trial: Trial) -> str:
    stage = trial.folder / "stage"
    stage.mkdir()
    worker = ClaudeWriterWorker(
        AgentProfile("live-writer", frozenset(WRITER_TOOLS), frozenset(TARGETS), False, work_live_ports.MAX_TURNS, 1),
        stage, runner=trial.tap, command=cast(str, trial.command), max_budget_usd=work_proc.LIVE_USD,
        denied_roots=(str(ROOT),), environ=dict(os.environ), home=str(Path.home()))
    result = _finish(trial, worker, worker.start(_texts()[2]))
    if result is None:
        return "time_limit"
    if result.status != "completed":
        return word(f"writer_{result.status}")
    there = {path.relative_to(stage).as_posix() for path in stage.rglob("*") if path.is_file()}
    return OK if there == set(TARGETS) else "files_wrong"


def _fill(stage: Path) -> None:
    for name, text in FILES.items():
        path = stage / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")


def _check(trial: Trial) -> str:
    stage = trial.folder / "stage"
    _fill(stage)
    result = work_checks.run_check(CHECK, stage=stage, jarvis_repo=False, timeout_s=trial.limit_s,
                                   output_cap=1 << 20)
    trial.tap.raw = result.stdout + result.stderr
    if result.timed_out:
        return "time_limit"
    return OK if result.exit_code == 0 else "test_not_green"


def _review(trial: Trial) -> str:
    stage, reviews = trial.folder / "stage", trial.folder / "reviews"
    _fill(stage)
    reviews.mkdir()
    brief, spec, _task = _texts()
    diff = "".join("".join(difflib.unified_diff([], text.splitlines(True), "/dev/null", f"b/{name}"))
                   for name, text in FILES.items())
    worker = CodexReviewWorker(
        AgentProfile("live-reviewer", frozenset(work_review.REVIEW_TOOLS), frozenset({"/"}), False,
                     work_live_ports.MAX_TURNS, 1),
        str(stage), str(reviews), runner=trial.tap, exe=cast(str, trial.command), home=str(Path.home()),
        environ=dict(os.environ), sleep=trial.sleep)
    result = _finish(trial, worker, worker.start(work_review.review_prompt(brief, spec, diff)))
    if result is None:
        return "time_limit"
    if result.status != "completed":
        refused = work_review.ARGUMENTS_REFUSED
        return refused if refused in result.evidence else word(f"reviewer_{result.status}")
    try:
        work_review.parse_review(result.summary)
    except (ValueError, RecursionError):
        return "review_unreadable"
    return OK


@dataclass(frozen=True)
class Seam:
    name: str
    program: str  # "claude", "codex" or "python"
    limit_s: float
    place: str  # where jarvis/ starts the program: "path:qualified name"
    act: Callable[[Trial], str]


SEAMS = (
    Seam("clarify_questions", "claude", 300.0, "jarvis/work_plan_model.py:_ask", _questions),
    Seam("clarify_answers", "claude", 300.0, "jarvis/work_plan_model.py:_ask", _answers),
    Seam("plan", "claude", 300.0, "jarvis/work_plan_model.py:_ask", _plan),
    Seam("writer", "claude", 900.0, "jarvis/workers/claude.py:ClaudeWriterWorker.start", _writer),
    Seam("check", "python", 120.0, "jarvis/work_checks.py:_spawn_owned", _check),
    Seam("review", "codex", 600.0, "jarvis/workers/codex_review.py:CodexReviewWorker._spawn", _review),
)
BY_NAME = {seam.name: seam for seam in SEAMS}


# --- the hash of a command and its prompt -----------------------------------
class _NotStarted(Exception):
    """The silent runner: the command was built and nothing was started."""


class Silent:
    """A runner that notes what the product would start, and starts nothing."""

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    def start(self, argv: list[str], cwd: str, env: dict[str, str], stdin: str, verify_cwd: Any) -> object:
        settings = ""
        if "--settings" in argv[:-1]:
            path = Path(argv[argv.index("--settings") + 1])
            settings = path.read_text(encoding="utf-8") if path.is_file() else ""
        self.seen.append({"argv": list(argv), "stdin": stdin, "settings": settings})
        raise _NotStarted

    def poll(self, handle: Any) -> int | None:
        return 1

    def kill(self, handle: Any) -> None:
        return None

    def output(self, handle: Any) -> str:
        return ""


@contextlib.contextmanager
def _silent_check(silent: Silent) -> Iterator[None]:
    """work_checks starts its program itself; while the hash is made it does not."""
    real = work_checks._spawn_owned

    def noted(argv: list[str], env: dict[str, str], cwd: Path) -> Any:
        silent.seen.append({"argv": list(argv), "stdin": "", "settings": ""})
        raise work_checks.CheckRefused("spawn_failed", "only the command was wanted")

    work_checks._spawn_owned = noted
    try:
        yield
    finally:
        work_checks._spawn_owned = real


def _plain(text: str, folder: str) -> str:
    """text without the parts that change by themselves: folders, times, random names.

    A permission rule spells a folder letter by letter ([jJ][aA]...); that is read as the plain letter first."""
    known = {"<python>": sys.executable, "<trial>": folder, "<temp>": tempfile.gettempdir(),
             "<jarvis>": str(ROOT), "<home>": str(Path.home())}
    text = re.sub(r"\[([a-z])([A-Z])\]", lambda pair: pair[1] if pair[1] == pair[2].lower() else pair[0], text)
    spelled = {(form, name) for name, path in known.items() for form in (path, os.path.realpath(path))}
    for path, name in sorted(spelled, key=lambda one: (-len(one[0]), one)):
        parts = [re.escape(part) for part in re.split(r"[\\/]+", path) if part]
        if parts and re.fullmatch(r"[A-Za-z]:", path[:2]):  # C:\ is also written //c/ in a permission rule
            parts[0] = f"(?:{parts[0]}|(?<![a-z0-9])[\\\\/]+{path[0]})"
        text = re.sub(r"[\\/]+".join(parts), lambda _found, name=name: name, text, flags=re.IGNORECASE)
    text = re.sub(r"\b(jarvis-[a-z-]*-|codex-review-)[a-z0-9_]{8}\b", r"\1<random>", text)
    text = re.sub(r'(now_epoch\\*": ?)\d+', r"\1<time>", text)  # the quotes of a prompt are escaped here
    return re.sub(r"\b[0-9a-f]{32}\b", "<random>", text)


def fingerprint(seam: Seam, command: str | None) -> str | None:
    """The hash of what the product would start for this seam now; None when it builds nothing."""
    if command is None:
        return None
    silent = Silent()
    with tempfile.TemporaryDirectory(prefix="real-tools-hash-") as made:
        folder = os.path.realpath(made)  # the workers refuse a short (8.3) spelling
        trial = Trial(Path(folder), Tap(silent), command, seam.limit_s, sleep=lambda _seconds: None)
        with _silent_check(silent), contextlib.suppress(Exception):
            seam.act(trial)
    if not silent.seen:
        return None
    for one in silent.seen:
        one["argv"][0] = Path(one["argv"][0]).name.lower()
    plain = _plain(json.dumps(silent.seen, ensure_ascii=False, sort_keys=True), folder)
    return hashlib.sha256(plain.encode("utf-8", "replace")).hexdigest()


# --- the world: what a test puts something else in the place of --------------
def _programs() -> dict[str, str | None]:
    return {"claude": getattr(brain_runtime.production_config({}, Path.cwd()), "command", None),
            "codex": codex.codex_executable(), "python": sys.executable}


def _version(program: str, command: str) -> str:
    """The answer to "--version" (it starts no model), or "" when there is none to read."""
    if program == "python":
        return platform.python_version()
    env = codex._environment() if program == "codex" else scrubbed_env()
    try:
        done = subprocess.run([command, "--version"], env=env, stdin=subprocess.DEVNULL, capture_output=True,
                              timeout=VERSION_LIMIT_S, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return ""
    return version_of(done.returncode, done.stdout)


def version_of(code: int, answer: bytes) -> str:
    found = re.search(rb"(?<![\w.])\d{1,6}(?:\.\d{1,6}){1,3}(?:-[0-9A-Za-z.]{1,30})?(?![\w.])", answer[:400])
    return found.group().decode("ascii") if code == 0 and found else ""


@dataclass
class World:
    record: Path = ROOT / "build" / "real_tools" / "last.json"
    fixtures: Path = ROOT / "tests" / "fixtures" / "real_tools"
    home: Path = field(default_factory=Path.home)
    programs: Callable[[], dict[str, str | None]] = _programs
    version: Callable[[str, str], str] = _version
    runner: Callable[[], Any] = lambda: work_intake._Runner(work_proc.LIVE_OUTPUT_CAP)
    clock: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.time


# --- the record on disk ------------------------------------------------------
def _read_json(path: Path) -> Any:
    """The JSON of a small file. FileNotFoundError: not there; other OSError: not readable; ValueError: damaged."""
    with open(path, "rb") as file:
        data = file.read(MAX_FILE + 1)
    if len(data) > MAX_FILE:
        raise ValueError("too large")
    try:
        return json.loads(data.decode("utf-8"))
    except RecursionError:
        raise ValueError("too deep") from None


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(f"{path.name}.{os.getpid()}.part")
    part.write_text(json.dumps(value, ensure_ascii=True, indent=1) + "\n", encoding="ascii", newline="\n")
    os.replace(part, path)


@contextlib.contextmanager
def _locked(path: Path, sleep: Callable[[float], None]) -> Iterator[None]:
    """One writer at a time for a read-change-write of this file; OSError when another one keeps it. The lock is
    the system's own, on an open file beside it, so it ends with its holder."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(path.with_name(f"{path.name}.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        for left in reversed(range(LOCK_TRIES)):
            try:
                _os_lock(handle)
                break
            except OSError:
                if not left:
                    raise
                sleep(LOCK_GAP_S)
        yield
    finally:
        os.close(handle)


def _os_lock(handle: int) -> None:
    """Lock byte 0 without waiting; OSError when another handle holds it."""
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


# --- an answer without its own run and its own person ------------------------
_TRIAL_MARK = re.compile(r"<trial:([0-9]{1,2})>")
_TIME_MARK = re.compile(r"<now([+-][0-9]{1,120})>")  # 20 digits and e99 at most
_ESCAPE = re.compile(r'(?<!\\)(\\+)(?!["\\])(?:u([0-9a-fA-F]{4})|([/nrt]))?')
_MEANT = {"/": "/", "n": "\n", "r": "\r", "t": "\t", None: ""}
_END = re.compile(r'(?<![A-Za-z0-9_])(expires_at\\*"\s*:\s*)'
                  r"([0-9]{1,20}(?:\.[0-9]{1,20})?(?:[eE][+-]?[0-9]{1,2})?)(?![0-9.eE])")
_CLEAN = (  # for plain text only; a mail is first, because its name may hold an id
    (re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+"), "<mail>"),
    # any other spelling of a folder of a person (8.3 name, /c/, another person), and the "C--Users-x" form
    (re.compile(r"(?:[a-z]:|/(?:mnt/)?[a-z])[\\/]+Users[\\/\n\r\t]+[^\\/\"'\s<>:|*?]+", re.IGNORECASE), "<home>"),
    (re.compile(r"[a-z]--Users-[a-z0-9]+", re.IGNORECASE), "<home>"),
    # the value ends at a quote like its first one, or at a bare one; a quote inside it has more backslashes
    (re.compile(r'(?<![A-Za-z0-9_])((?:session|thread|request|conversation)_?id\\*"\s*:\s*(\\*"))'
                r'(?:(?!(?<!\\)(?:\2|")).)*', re.IGNORECASE | re.DOTALL), r"\1<id>"),
    (re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE), "<id>"),
    (re.compile(r"(?:msg|req|toolu|resp|sess)_[A-Za-z0-9]{16,}"), "<id>"),
)


def _meant(found: re.Match[str]) -> str:
    """What one run of backslashes stands for, however often the text was put into JSON."""
    char = chr(int(found[2], 16)) if found[2] else _MEANT[found[3]]
    if char == '"':
        return '\\"'  # still a quote inside a value, not its end
    # 1, 2, 4, 8... are the escape alone; any other count before a letter like "\u00e7" is a path's slash and the letter
    slash = not char or not char.isascii() and len(found[1]) & (len(found[1]) - 1)
    return ("\\" if slash else "") + char


def _unescaped(text: str) -> str:
    """The text without JSON escapes; only a quote keeps its backslashes. One linear pass takes any depth, the
    others are for an escape that was itself written as an escape."""
    for _ in range(PLAIN_ROUNDS):
        before, text = text, _ESCAPE.sub(_meant, text).encode("utf-16-le", "surrogatepass").decode(
            "utf-16-le", "surrogatepass")  # joins the two halves of a letter like an emoji
        if text == before:
            break
    return text


def _folder_form(folder: Path) -> re.Pattern[str]:
    """This folder in plain text: either slash, any letter case. Group 1: its first slashes."""
    first, *rest = re.split(r"[\\/]+", str(folder).rstrip("\\/"))

    def step(slashes: str, name: str) -> str:
        # _unescaped reads the start of "\nora" as a line break, so that form of a name is looked for too
        read = {_unescaped("\\" + form) for form in (name, name.lower())}
        return "(?:" + "|".join([slashes + re.escape(name), *(re.escape(x) for x in sorted(read) if x[0] != "\\")]) + ")"
    # a form that begins with its slashes is tried once for each run of them: a long run stays linear
    lead = r"(\\+|/+)" if first else r"((?<!\\)\\+|(?<!/)/+)"
    steps = [step(r"(?:\\+|/+)" if at else lead, name) for at, name in enumerate(rest)]
    return re.compile(re.escape(first) + ("".join(steps) or "()") + r"(?![\w-])", re.IGNORECASE)


def _spellings(folder: Path) -> list[Path]:
    """This folder as Windows, WSL (/mnt/c/x) and Git Bash (/c/x) write it, the longer one first."""
    drive, rest = folder.drive, str(folder)[2:]
    return [folder, *(Path(f"{lead}{drive[0]}{rest}") for lead in ("/mnt/", "/") if len(drive) == 2)]


def cleaned(raw: str, folder: Path | None, home: Path, now: float) -> str:
    """The answer as plain text, at most the whole lines of its first MAX_RAW characters, with marks in place of
    what belongs to one run or one person: the trial folder (0 in its mark for "/", 1 for a backslash), the home
    folder, ids, a mail address, and the end time, kept as its distance from now. ``replayed`` puts a folder and a
    time back."""
    text = _unescaped(raw if len(raw) <= MAX_RAW else raw[:raw.rfind("\n", 0, MAX_RAW) + 1])
    for path in sorted({folder, Path(os.path.realpath(folder))}, key=str) if folder else ():
        for form in _spellings(path):
            text = _folder_form(form).sub(lambda m: "<trial:0>" if (m[1] or "")[:1] == "/" else "<trial:1>", text)
    for form in _spellings(home):
        text = _folder_form(form).sub("<home>", text)
    text = re.sub(re.escape(re.sub(r"[^A-Za-z0-9]", "-", str(home))), "<home>", text, flags=re.IGNORECASE)
    for pattern, mark in _CLEAN:
        text = pattern.sub(mark, text)
    return _END.sub(lambda m: f"{m[1]}<now{int(m[2] if m[2].isdigit() else float(m[2])) - int(now):+d}>", text)


def replayed(answer: str, folder: Path, now: float) -> str:
    """A cleaned answer as the program could have written it for this trial folder at this time: what plain text
    cannot hold inside a JSON string is an escape again, once for each JSON text it stands in."""
    depth, parts = 0, re.split(r"[\\/]+", str(folder))

    def escaped(found: re.Match[str]) -> str:
        nonlocal depth
        if found[1] is not None:  # a quote: 0, 1, 3, 7... backslashes at the end belong to it, one level each
            level = (~len(found[1]) & (len(found[1]) + 1)).bit_length() - 1
            depth = level if depth > level else level + 1
            return found[0]
        plain = "\\".join(parts) if found[2] else found[0]
        for _ in range(min(depth, PLAIN_ROUNDS) if found[2] or len(plain) == 1 else 0):
            plain = json.dumps(plain, ensure_ascii=False)[1:-1]
        return plain
    # an escape that is still there is one of an older record, which kept them
    text = re.sub(r'(\\*)"|\\(?:[/nrt]|u[0-9a-fA-F]{4}|\\+)|[\x00-\x1f\\]|(<trial:1>)', escaped, answer)
    text = _TRIAL_MARK.sub(lambda m: ("\\" * int(m[1]) or "/").join(parts), text)
    return _TIME_MARK.sub(lambda m: str(int(now) + int(m[1])), text)


def _good_row(row: Any) -> bool:
    if type(row) is not dict or set(row) != {"time", "version", "hash", "result", "seconds", "answer", "cut"}:
        return False
    if any(type(row[key]) is not str for key in ("version", "hash", "result", "answer")) or type(row["cut"]) is not bool:
        return False
    if any(type(row[key]) not in (int, float) or not 0 <= row[key] < MAX_TIME for key in ("time", "seconds")):
        return False
    return word(row["result"], "") == row["result"] != "" and len(row["answer"]) <= MAX_RAW


def read_rows(path: Path) -> dict[str, Any]:
    """Seam name -> row, None for a row that cannot be read. Raises like _read_json."""
    found = _read_json(path)
    if type(found) is not dict or found.get("version") != 1 or type(found.get("seams")) is not dict:
        raise ValueError("not a record")
    return {name: row if _good_row(row) else None for name, row in found["seams"].items() if name in BY_NAME}


# --- the three modes ---------------------------------------------------------
def _main_checkout() -> Path | None:
    """The main checkout when this code runs in a linked git worktree, else None. Doubt is a ValueError."""
    git = ROOT / ".git"
    try:
        if stat.S_ISDIR(os.lstat(git).st_mode):  # this is the main checkout
            return None
    except FileNotFoundError:  # a copy without git
        return None
    with git.open("rb") as handle:
        raw = handle.read(MAX_GIT_FILE + 1)
    found = re.fullmatch(rb"gitdir: ([^\0\r\n]+)\r?\n?", raw)
    if found is None or len(raw) > MAX_GIT_FILE:
        raise ValueError("the .git file cannot be read")
    folder = os.path.normpath(os.path.join(ROOT, found[1].decode("utf-8")))  # it may be relative to this folder
    if not app_home.plain_local(folder):  # before any other look at the path
        raise ValueError("the .git file names no plain local folder")
    gitdir = Path(folder)
    if gitdir.parent.name != "worktrees" or gitdir.parents[1].name != ".git" or not gitdir.is_dir():
        raise ValueError("the .git file names no worktree of a checkout")
    return gitdir.parents[2]


def _refused_root(given: str, home: Path) -> str:
    """Why the trial folder cannot go below this folder, or ""."""
    if not os.path.isabs(given):
        return "not_absolute"
    try:
        relation = work_planner.checkout_relation(given)[0]  # judged before any other look at the path
        main = _main_checkout()  # a plain worktree has no home mark, so the line above knows only this folder
        if relation is None and main is not None:
            relation = work_planner._relation(given, main)[0]
        real = Path(os.path.realpath(given))
        if not real.is_dir():
            return "not_a_folder"
        private = Path(os.path.realpath(home / ".jarvis"))
    except (OSError, ValueError):
        return "cannot_be_judged"
    if relation is not None:
        return "holds_or_is_in_the_jarvis_checkout"
    return "in_the_private_folder" if real.is_relative_to(private) else ""


def run_seam(seam: Seam, command: str | None, folder: Path, world: World) -> tuple[str, str]:
    """(ok or a closed refusal word, the raw answer) of one real trial."""
    if command is None:
        return "program_missing", ""
    tap = Tap(world.runner())
    try:
        folder.mkdir()
        result = seam.act(Trial(folder, tap, command, seam.limit_s, world.clock, world.sleep, world.now))
    except Exception as error:  # noqa: BLE001 - one broken seam is a word in the record, the next one still runs
        result = word(getattr(error, "code", None), "unexpected_error")
    return result, tap.raw if type(tap.raw) is str else ""


def _run(world: World, root: str, only: str | None) -> int:
    refused = _refused_root(root, world.home)
    if refused:
        print(f"REFUSED: --root {refused}")
        return 2
    try:
        with _locked(world.record, world.sleep):  # an open record would stop the write of another run on Windows
            try:
                read_rows(world.record)
            except (FileNotFoundError, ValueError):
                pass
            except OSError:
                print("REFUSED: the last record cannot be read")
                return 2
    except (OSError, ValueError):  # a path with a NUL is a ValueError
        print("REFUSED: the record cannot be changed")
        return 2
    looked, programs, versions = world.now(), world.programs(), {}
    for program in ("claude", "codex", "python"):
        path = programs.get(program)
        versions[program] = world.version(program, path) if path else ""

    def keep(name: str, row: dict[str, Any]) -> bool:
        """Put this one row into the record as it is now: another run may have written its own since. What a later
        run wrote stays, its row of this seam and its look at the versions."""
        try:
            with _locked(world.record, world.sleep):
                try:
                    rows = {old: kept for old, kept in read_rows(world.record).items() if kept is not None}
                except (FileNotFoundError, ValueError):
                    rows = {}  # nothing there, or damaged: nothing old is believed
                now, seen = world.now(), dict(versions)
                if name not in rows or not row["time"] < rows[name]["time"] <= now:
                    rows[name] = row
                for other, kept in sorted(rows.items(), key=lambda item: item[1]["time"]):
                    if looked < kept["time"] <= now:
                        seen[BY_NAME[other].program] = kept["version"]
                _write_json(world.record, {
                    "version": 1,
                    "time": datetime.fromtimestamp(now, timezone.utc).isoformat(timespec="seconds"),
                    "claude": seen["claude"], "codex": seen["codex"], "seams": rows})
        except OSError:
            print("REFUSED: the record cannot be changed")
            return False
        return True

    folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="real-tools-", dir=root)))
    print(f"trial folder: {folder}")
    bad = 0
    for seam in SEAMS:
        if only not in (None, seam.name):
            continue
        command = programs.get(seam.program)
        row = {"time": world.now(), "version": versions[seam.program], "hash": fingerprint(seam, command) or "",
               "result": "not_finished", "seconds": 0.0, "answer": "", "cut": False}
        if not keep(seam.name, row):  # the old good row is gone before the program starts
            return 2
        began, own = world.clock(), folder / seam.name
        result, raw = run_seam(seam, command, own, world)
        answer = cleaned(raw, own, world.home, world.now())
        row.update(result=result, seconds=round(world.clock() - began, 1), answer=answer[:MAX_RAW],
                   cut=max(len(raw), len(answer)) > MAX_RAW)
        if not keep(seam.name, row):
            return 2
        bad += result != OK
        print(f"{seam.name}: {result} ({row['seconds']} s)")
    return 1 if bad else 0


def stale_because(seam: Seam, row: Any, hash_now: str | None, version_now: str, now: float) -> str:
    """Why the last run of a seam says nothing about today, or ""."""
    if row is None:
        return "record unreadable"
    if row["result"] != OK:
        return f"last run failed: {row['result']}"
    if hash_now is None:
        return "command cannot be built"
    if row["hash"] != hash_now:
        return "prompt or command changed"
    if not version_now:
        return f"version of {seam.program} unreadable"
    if row["version"] != version_now:
        return f"version of {seam.program} changed"
    if row["time"] > now:
        return "time of the last run is in the future"
    return "older than 36 hours" if now - row["time"] > MAX_AGE_S else ""


def _status(world: World) -> int:
    damaged, rows = False, {}
    try:
        rows = read_rows(world.record)
    except FileNotFoundError:
        pass  # never run
    except (OSError, ValueError):
        damaged = True
    programs, stale = world.programs(), 0
    versions = {name: world.version(name, path) if path else "" for name, path in programs.items()}
    for seam in SEAMS:
        why = "record unreadable" if damaged else "never run"
        if seam.name in rows:
            why = stale_because(seam, rows[seam.name], fingerprint(seam, programs.get(seam.program)),
                                versions.get(seam.program, ""), world.now())
        stale += bool(why)
        print(f"stale  {seam.name}: {why}" if why else f"fresh  {seam.name}")
        if seam.program != "python":
            print(f"       recorded answer: {_recorded(world.fixtures / f'{seam.name}.json', seam)}")
    return 1 if stale else 0


def read_fixture(path: Path, seam: Seam) -> dict[str, str]:
    """A recorded real answer. form "raw": what the program wrote; "text": only the model's own words."""
    found = _read_json(path)
    if type(found) is not dict or set(found) != {"seam", "form", "expected", "source", "answer"} or \
            any(type(value) is not str for value in found.values()):
        raise ValueError("not a recorded answer")
    if found["seam"] != seam.name or found["form"] not in ("raw", "text") or word(found["expected"], "") == "":
        raise ValueError("not a recorded answer of this seam")
    return found


def _recorded(path: Path, seam: Seam) -> str:
    try:
        found = read_fixture(path, seam)
    except FileNotFoundError:
        return "missing"
    except (OSError, ValueError):
        return "unreadable"
    return "good" if found["expected"] == OK else f"only one the reader refuses ({found['expected']})"


def _record(world: World) -> int:
    try:
        rows = read_rows(world.record)
    except (OSError, ValueError):
        print("REFUSED: there is no last run that can be read")
        return 2
    missed = 0
    for seam in SEAMS:
        if seam.program == "python":
            continue
        row = rows.get(seam.name)
        if row is None or row["result"] != OK or row["cut"] or not row["answer"]:
            missed += 1
            print(f"{seam.name}: not copied (no good whole answer)")
            continue
        answer = cleaned(row["answer"], None, world.home, row["time"])  # the record may be older than the cleaning
        if seam.name == "plan" and not _TRIAL_MARK.search(answer):
            missed += 1
            print(f"{seam.name}: not copied (it names the folder of its own run; run it again)")
            continue
        when = datetime.fromtimestamp(row["time"], timezone.utc).date().isoformat()
        _write_json(world.fixtures / f"{seam.name}.json", {
            "seam": seam.name, "form": "raw", "expected": OK,
            "source": f"--run of {when}, {seam.program} {row['version']}", "answer": answer})
        print(f"{seam.name}: copied")
    return 1 if missed else 0


def main(argv: list[str] | None = None, *, world: World | None = None) -> int:
    parser = argparse.ArgumentParser(description="Ask the real programs whether JARVIS still reads their answers.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run", action="store_true", help="run the trials (real calls)")
    mode.add_argument("--status", action="store_true", help="say which seams are stale; no trial is run")
    mode.add_argument("--record", action="store_true", help="copy the good answers of the last run to the fixtures")
    parser.add_argument("--root", help="with --run: an existing folder; the trial makes a new one below it")
    parser.add_argument("--only", choices=sorted(BY_NAME), help="with --run: this seam alone")
    given = parser.parse_args(argv)
    if given.run != (given.root is not None) or (given.only and not given.run):
        parser.error("--run needs --root; --root and --only go with --run")
    paid = [name for name in PAID_KEYS if name in os.environ]
    if paid:
        print(f"REFUSED: a paid key is set: {', '.join(paid)}")
        return 2
    world = world or World()
    if given.run:
        return _run(world, given.root, given.only)
    return _status(world) if given.status else _record(world)


if __name__ == "__main__":
    sys.exit(main())
