"""Put one finished commit into a new folder with a one-page summary (AC7DELIVER1).

``deliver`` exports the commit with ``stage_git`` and writes ``OZET.txt`` beside it: what was
asked, each acceptance example with its check result, and how to run the result, as text.
Nothing is started, the repository is only read, and the destination has no default.

``prepare`` and ``publish`` are the two halves of it for a caller that must ask something right
before the result appears: all that is slow or can fail comes first and leaves no trace at the
destination, the second half is one rename. Whoever prepared calls ``discard`` in the end.

``CheckResult`` names no commit, so this module cannot prove that a check ran on the
delivered commit: the caller must pass results of checks it ran on exactly that commit.
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from jarvis.clarify import MAX_EXAMPLES, MAX_TEXT, AcceptanceExample, ProjectBrief
from jarvis.stage_git import _OID, _RESERVED, StageGitError, _linked, export_commit, tree_of
from jarvis.work_checks import CHECK_TEMPLATES, CheckRefused, CheckResult, _ran_tool, _template
from jarvis.work_regress import parse_output

__all__ = ["Delivered", "DeliverRefused", "PAGE", "RESULT", "Prepared", "deliver", "discard", "prepare", "publish"]

PAGE = "OZET.txt"
RESULT = "sonuc"
#: The page is kept in memory and compared whole. A longer one is refused before anything is made.
MAX_PAGE = 64 * 1024
_HEADER = "JARVIS TESLİM ÖZETİ, commit "
#: unittest and pytest: a skipped or expected-to-fail test did not show that the example works.
#: pytest's "deselected" is accepted: those tests were never part of the requested run.
_UNPROVEN = re.compile(r"\b(?:skipped|expected failures)=[1-9]|\b[1-9]\d* (?:skipped|xfailed)\b")
_COLOUR = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


class DeliverRefused(CheckRefused):
    """Nothing was delivered. ``code`` is the stable machine reason; ``deliver`` returns it."""


@dataclass(frozen=True, slots=True)
class Delivered:
    folder: Path
    #: The summary page inside ``folder``.
    page: Path
    commit: str


@dataclass(frozen=True, slots=True)
class Prepared:
    """A complete delivery that is not at its place yet."""

    work: Path
    done: Delivered
    #: The parents of the place that ``prepare`` had to make, the deepest one last.
    made: tuple[Path, ...]
    #: The bytes of the page: an equal delivery at the place is told by them and by nothing else.
    page: bytes = b""


def deliver(repo: str | Path, commit: str, dest: str | Path, *, brief: ProjectBrief,
            checks: tuple[tuple[tuple[str, ...] | None, CheckResult | None], ...],
            how_to_run: tuple[str, ...]) -> Delivered | DeliverRefused:
    """Deliver ``commit`` of ``repo`` into the new folder ``dest``. Never raises on bad input.

    ``checks`` goes by position with ``brief.acceptance_examples``: the requested argv and its
    result, ``None`` for what there is not. A second call for the same commit and ``dest``
    returns the first delivery untouched; any other existing ``dest`` is refused.
    """
    try:
        source, done, text = _asked(repo, commit, dest, brief, checks, how_to_run)
        if _exists_unlinked(done.folder):
            if _is_delivery(done):
                return done
            raise DeliverRefused("destination_exists", "the folder is not a delivery of this commit")
        prepared = _build(source, done, text)
        try:
            return _rename(prepared)
        finally:
            discard(prepared)
    except DeliverRefused as refusal:
        return refusal


def prepare(repo: str | Path, commit: str, dest: str | Path, *, brief: ProjectBrief,
            checks: tuple[tuple[tuple[str, ...] | None, CheckResult | None], ...],
            how_to_run: tuple[str, ...]) -> Prepared | DeliverRefused:
    """Build the delivery in a new folder beside ``dest``; ``dest`` itself stays absent.

    Takes and refuses what ``deliver`` does, but any existing ``dest`` is refused. The caller
    owns the answer: ``publish`` it or not, and ``discard`` it afterwards in both cases.
    """
    try:
        source, done, text = _asked(repo, commit, dest, brief, checks, how_to_run)
        if _exists_unlinked(done.folder):
            raise DeliverRefused("destination_exists", "the folder is there already")
        return _build(source, done, text)
    except DeliverRefused as refusal:
        return refusal


def publish(prepared: Prepared) -> Delivered | DeliverRefused:
    """Give the prepared folder its name, with one rename; a refusal means nothing was delivered.

    An equal delivery that is at the place already is the answer, and nothing is moved.
    """
    if os.path.lexists(prepared.done.folder):
        if _is_there(prepared):
            return prepared.done
        return DeliverRefused("destination_exists", "the folder is there already")
    try:
        return _rename(prepared)
    except DeliverRefused as refusal:
        return refusal


def discard(prepared: Prepared) -> None:
    """Take away what ``prepare`` made and ``publish`` did not use; a published result stays."""
    _clear(prepared.work, prepared.made)


def _asked(repo: object, commit: object, dest: object, brief: ProjectBrief, checks: tuple,
           how_to_run: tuple[str, ...]) -> tuple[Path, Delivered, str]:
    if type(commit) is not str or not _OID.fullmatch(commit):
        raise DeliverRefused("bad_commit", "a full lowercase commit id is needed")
    text = _page(commit, brief, checks, how_to_run, dest)
    source, folder = _plain(repo), _plain(dest)
    return source, Delivered(folder, folder / PAGE, commit), text


def _make(work: Path, made: list[Path]) -> None:
    """``work.mkdir(parents=True)``; ``made`` gets only the parents that this very call made."""
    def parents(folder: Path) -> None:
        if folder != folder.parent and not folder.exists():
            parents(folder.parent)
            with suppress(FileExistsError):  # another call was faster, so it is not ours
                folder.mkdir()
                made.append(folder)

    for last in (False, False, True):
        try:
            parents(work.parent)
            return work.mkdir()
        except FileNotFoundError:  # a failing call took away the empty parent it had made
            if last:
                raise


def _build(repo: Path, done: Delivered, text: str) -> Prepared:
    """Build beside the destination, so that ``done.folder`` is ever complete or absent."""
    # shortcut: a killed process leaves this sibling behind, sweep it if orphans ever pile up.
    work = done.folder.parent / f".teslim-{secrets.token_hex(4)}"
    made: list[Path] = []
    try:
        page = text.encode("utf-8")
        if len(page) > MAX_PAGE:
            raise DeliverRefused("page_too_long", "the summary page is over the cap")
        if Path(os.path.realpath(done.folder)).is_relative_to(os.path.realpath(repo)):
            raise DeliverRefused("inside_repo", "the destination lies in the repository")
        tree_of(repo, done.commit)  # a bad commit is refused before anything is made
        _outside(repo, done.folder)
        try:
            _make(work, made)
            export_commit(repo, done.commit, work / RESULT)
            with open(work / PAGE, "xb") as file:
                file.write(page)
        except BaseException:
            _clear(work, tuple(made))
            raise
    except (StageGitError, ValueError, OSError, RecursionError) as exc:  # _make recurses per parent
        raise DeliverRefused("delivery_failed", f"{type(exc).__name__}: {exc}") from exc
    return Prepared(work, done, tuple(made), page)


def _rename(prepared: Prepared) -> Delivered:
    try:
        os.rename(prepared.work, prepared.done.folder)  # on Windows this never replaces a target
    except OSError as exc:
        if _is_there(prepared):  # an equal call was faster, or a mapped drive failed after the rename
            return prepared.done
        raise DeliverRefused("delivery_failed", f"{type(exc).__name__}: {exc}") from exc
    return prepared.done


def _is_there(prepared: Prepared) -> bool:
    """Whether the place holds an equal delivery: this commit and the same page."""
    try:
        page = _read_page(prepared.done)
    except (DeliverRefused, OSError):  # a missing, linked or unreadable page proves nothing
        return False
    return bool(page) and page == prepared.page


def _read_page(done: Delivered) -> bytes | None:
    """The page of the delivery at the place, checked and read through one open file.

    None: what stands there is no delivery. A DeliverRefused (a link, a second name of the file)
    or an OSError: nobody can say, and a missing part is a FileNotFoundError.
    """
    _exists_unlinked(done.folder)  # first: the path of the page would follow a link in the way
    before = os.lstat(done.page)  # a link is not even opened
    if _linked(before):
        raise DeliverRefused("linked_path", str(done.page))
    if not stat.S_ISREG(before.st_mode):
        return None
    with open(done.page, "rb") as file:
        # Windows renames no folder with an open file in it, so what is checked now is what is read.
        _exists_unlinked(done.folder)  # again: a link can have come since the first check
        result = os.lstat(done.folder / RESULT)
        if _linked(result):
            raise DeliverRefused("linked_path", str(done.folder / RESULT))
        if not stat.S_ISDIR(result.st_mode):
            return None
        info = os.fstat(file.fileno())
        if info.st_nlink != 1 or not os.path.samestat(info, os.lstat(done.page)):
            raise DeliverRefused("linked_path", "the page is not one plain file")
        page = file.read(MAX_PAGE + 1)
    return page if len(page) <= MAX_PAGE else None


def _clear(work: Path, made: tuple[Path, ...]) -> None:
    shutil.rmtree(work, ignore_errors=True)
    for parent in reversed(made):  # deepest first; rmdir only ever takes an empty folder
        with suppress(OSError):
            os.rmdir(parent)


def _plain(value: object) -> Path:
    """A local absolute path that Windows reads as written: no UNC, "..", trailing dot or device."""
    if type(value) is not str and not isinstance(value, Path):
        raise DeliverRefused("bad_path", "not a path")
    path = Path(value)
    if (not re.fullmatch(r"[A-Za-z]:\\[^:\0]+", str(path)) or os.path.abspath(path) != str(path)
            or not all(_kept(part) for part in path.parts[1:])):
        raise DeliverRefused("bad_path", "a plain absolute path on a drive is needed")
    return path


def _kept(part: str) -> bool:
    """Whether Windows opens exactly this name; ``abspath`` only judges the end of the path."""
    # An 8.3 short name (PROGRA~1) passes here: the realpath check in _build() covers it.
    return not (part.endswith((" ", ".")) or part.startswith(" ") or not part.isprintable()
                or any(c in part for c in '<>:"|?*')
                or part.split(".")[0].rstrip(" ").upper() in _RESERVED)


def _outside(repo: Path, folder: Path) -> None:
    """Refuse a ``folder`` whose nearest existing parent is ``repo`` or lies in it, by identity."""
    for parent in folder.parents:
        try:
            # Without the prefix Windows drops an ending space and does not find the folder.
            real = Path(os.path.realpath(rf"\\?\{parent}", strict=True))
        except FileNotFoundError:
            continue
        if any(os.path.samefile(each, repo) for each in (real, *real.parents)):
            raise DeliverRefused("inside_repo", "the destination lies in the repository")
        return
    raise FileNotFoundError(folder.anchor)


def _exists_unlinked(folder: Path) -> bool:
    """Whether ``folder`` is there; a link in it or in any parent is refused.

    From the drive down, so nothing behind a link is looked at.
    """
    there = False
    for part in (*reversed(folder.parents), folder):
        try:
            info = os.lstat(part)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:  # ValueError: a path too long for Windows
            raise DeliverRefused("unreadable_path", type(exc).__name__) from exc
        if _linked(info):
            raise DeliverRefused("linked_path", str(part))
        there = there or part == folder
    return there


def _is_delivery(done: Delivered) -> bool:
    try:
        page = _read_page(done)
    except (DeliverRefused, OSError):
        return False
    return page is not None and page.startswith(f"{_HEADER}{done.commit}\n".encode())


def _line(value: object, code: str) -> str:
    """Caller text as one printable line, so it can never forge another line of the page."""
    if type(value) is not str or len(value) > MAX_TEXT:
        raise DeliverRefused(code, "not a text within the cap")
    line = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    if not line:
        raise DeliverRefused(code, "empty text")
    return line


def _page(commit: str, brief: object, checks: object, how_to_run: object, dest: object) -> str:
    """The summary page. ``dest`` is the delivery folder: the page names where the result lies."""
    if type(brief) is not ProjectBrief:
        raise DeliverRefused("bad_brief", "not a ProjectBrief")
    examples = getattr(brief, "acceptance_examples", None)
    if type(examples) is not tuple or not 0 < len(examples) <= MAX_EXAMPLES:
        raise DeliverRefused("bad_brief", "the examples are missing or too many")
    if type(checks) is not tuple or len(checks) != len(examples):
        raise DeliverRefused("bad_checks", "one check entry per example is needed")
    if type(how_to_run) is not tuple or not 0 < len(how_to_run) <= MAX_EXAMPLES:
        raise DeliverRefused("bad_how_to_run", "the lines are missing or too many")
    lines = [f"{_HEADER}{commit}", "", "Ne istendi:",
             f"  {_line(getattr(brief, 'goal', None), 'bad_brief')}", "", "Örnekler:"]
    for number, (example, entry) in enumerate(zip(examples, checks), 1):
        if type(example) is not AcceptanceExample or type(example.manual) is not bool:
            raise DeliverRefused("bad_brief", f"example {number}")
        if type(entry) is not tuple or len(entry) != 2:
            raise DeliverRefused("bad_checks", f"entry {number}")
        lines.append(f"  {number}. {_line(getattr(example, 'text', None), 'bad_brief')}")
        requested, result = entry
        if requested is not None:
            lines.append(f"     Kontrol: {_command(requested)}")
        if result is not None:
            _match(requested, result)
        lines.append(f"     Sonuç: {_verdict(example.manual, requested, result)}")
    lines += ["", f"Klasör: {_plain(dest) / RESULT}"]
    lines += ["", f"Nasıl çalıştırılır ({RESULT} klasöründe; JARVIS bunu senin için başlatmadı):"]
    lines += [f"  {_line(line, 'bad_how_to_run')}" for line in how_to_run]
    return "\n".join(lines) + "\n"


def _command(requested: object) -> str:
    if type(requested) is not tuple or any(type(arg) is not str for arg in requested):
        raise DeliverRefused("bad_checks", "the requested argv is not a tuple of texts")
    return _line(" ".join(requested), "bad_checks")


def _match(requested: tuple[str, ...] | None, result: object) -> None:
    """Refuse anything but a whole ``CheckResult`` of exactly the requested command."""
    if type(result) is not CheckResult:
        raise DeliverRefused("bad_checks", "not a CheckResult")
    # An instance made with ``__new__`` has unset slots.
    argv, runner, code = (getattr(result, name, ...) for name in ("argv", "runner", "exit_code"))
    if (type(argv) is not tuple or not argv or any(type(arg) is not str for arg in argv)
            or runner is not None and type(runner) is not str
            or code is not None and (type(code) is not int or abs(code) >= 1 << 32)
            or any(type(getattr(result, name, None)) is not str for name in ("stdout", "stderr"))
            or any(type(getattr(result, name, None)) is not bool for name in ("truncated", "timed_out"))):
        raise DeliverRefused("bad_checks", "an incomplete CheckResult")
    if requested is None or argv[1:] != requested[1:] or not _ran_tool(argv[0], requested[0]):
        raise DeliverRefused("result_mismatch", "the result is of another command")


def _verdict(manual: bool, requested: tuple[str, ...] | None, result: CheckResult | None) -> str:
    """One line in our own words; only a finished run that proves itself is called passed."""
    if manual:
        look = "SEN BAKACAKSIN, bu örnek elle kontrol edilir."
        return look if result is None else f"{look} Kontrolün sonucu: {_verdict(False, requested, result)}"
    if result is None:
        return "ÇALIŞTIRILMADI, bu örnek kontrol edilmedi."
    if result.timed_out or result.exit_code is None:
        return "GEÇMEDİ, kontrol süresi içinde bitmedi."
    if result.exit_code != 0:
        return f"GEÇMEDİ, kontrol {result.exit_code} koduyla bitti."
    if requested[:2] == ("npm", "test"):  # any script can print any total, so its text proves nothing
        return "BELİRSİZ, npm testi hatasız bitti (kod 0) ama kaç testin koştuğunu doğrulayamam."
    if _proven(requested, result):
        return "GEÇTİ."
    return "BELİRSİZ, kontrol çalıştı ama örneğin geçtiğini kanıtlamadı."


def _proven(requested: tuple[str, ...] | None, result: CheckResult) -> bool:
    """Whether an exit 0 is proven by a known form of the check's own output; a closed list."""
    try:
        prefix, args = _template(requested)
    except CheckRefused:
        return False
    if result.truncated or result.runner != CHECK_TEMPLATES[prefix][1]:
        return False
    if prefix == ("ruff", "check"):  # its exit code is its result, unless an option changes that
        return not any(arg.startswith(("-", "@")) for arg in args)
    output = _COLOUR.sub("", f"{result.stdout}\n{result.stderr}")
    try:
        parsed = parse_output(output, result.runner)
    except ValueError:
        return False
    return parsed.total > 0 and not parsed.failed_ids and not _UNPROVEN.search(output)
