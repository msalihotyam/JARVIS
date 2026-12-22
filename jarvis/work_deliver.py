"""Put one finished commit into a new folder with a one-page summary (AC7DELIVER1).

``deliver`` exports the commit with ``stage_git`` and writes ``OZET.txt`` beside it: what was
asked, each acceptance example with its check result, and how to run the result, as text.
Nothing is started, the repository is only read, and the destination has no default.

``CheckResult`` names no commit, so this module cannot prove that a check ran on the
delivered commit: the caller must pass results of checks it ran on exactly that commit.
"""
from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path

from jarvis.clarify import MAX_EXAMPLES, MAX_TEXT, AcceptanceExample, ProjectBrief
from jarvis.stage_git import _OID, StageGitError, _linked, export_commit
from jarvis.work_checks import CheckRefused, CheckResult, _ran_tool
from jarvis.work_regress import parse_output

__all__ = ["Delivered", "DeliverRefused", "PAGE", "RESULT", "deliver"]

PAGE = "OZET.txt"
RESULT = "sonuc"
_HEADER = "JARVIS TESLİM ÖZETİ, commit "
#: A skipped or expected-to-fail test did not show that the example works.
_UNPROVEN = re.compile(r"\b(?:skipped|expected failures)=[1-9]|\b[1-9]\d* (?:skipped|xfailed|todo)\b"
                       r"|^# (?:skipped|todo) [1-9]", re.MULTILINE)


class DeliverRefused(CheckRefused):
    """Nothing was delivered. ``code`` is the stable machine reason; ``deliver`` returns it."""


@dataclass(frozen=True, slots=True)
class Delivered:
    folder: Path
    #: The summary page inside ``folder``.
    page: Path
    commit: str


def deliver(repo: str | Path, commit: str, dest: str | Path, *, brief: ProjectBrief,
            checks: tuple[tuple[tuple[str, ...] | None, CheckResult | None], ...],
            how_to_run: tuple[str, ...]) -> Delivered | DeliverRefused:
    """Deliver ``commit`` of ``repo`` into the new folder ``dest``. Never raises on bad input.

    ``checks`` goes by position with ``brief.acceptance_examples``: the requested argv and its
    result, ``None`` for what there is not. A second call for the same commit and ``dest``
    returns the first delivery untouched; any other existing ``dest`` is refused.
    """
    try:
        if type(commit) is not str or not _OID.fullmatch(commit):
            raise DeliverRefused("bad_commit", "a full lowercase commit id is needed")
        text = _page(commit, brief, checks, how_to_run)
        source, folder = _plain(repo), _plain(dest)
        done = Delivered(folder, folder / PAGE, commit)
        if _exists_unlinked(folder):
            if _is_delivery(done):
                return done
            raise DeliverRefused("destination_exists", "the folder is not a delivery of this commit")
        if Path(os.path.realpath(folder)).is_relative_to(os.path.realpath(source)):
            raise DeliverRefused("inside_repo", "the destination lies in the repository")
        _write(source, done, text)
        return done
    except DeliverRefused as refusal:
        return refusal


def _write(repo: Path, done: Delivered, text: str) -> None:
    """Build beside the destination and rename last: ``done.folder`` is complete or absent."""
    # shortcut: a killed process leaves this sibling behind, sweep it if orphans ever pile up.
    work = done.folder.parent / f".teslim-{secrets.token_hex(4)}"
    try:
        work.mkdir(parents=True)
        try:
            export_commit(repo, done.commit, work / RESULT)
            with open(work / PAGE, "x", encoding="utf-8", newline="\n") as page:
                page.write(text)
            os.rename(work, done.folder)  # on Windows this never replaces an existing target
        finally:
            shutil.rmtree(work, ignore_errors=True)
    except (StageGitError, ValueError, OSError) as exc:
        raise DeliverRefused("delivery_failed", f"{type(exc).__name__}: {exc}") from exc


def _plain(value: object) -> Path:
    """A local absolute path that Windows reads as written: no UNC, "..", trailing dot or device."""
    if type(value) is not str and not isinstance(value, Path):
        raise DeliverRefused("bad_path", "not a path")
    path = Path(value)
    if not re.fullmatch(r"[A-Za-z]:\\[^:\0]+", str(path)) or os.path.abspath(path) != str(path):
        raise DeliverRefused("bad_path", "a plain absolute path on a drive is needed")
    return path


def _exists_unlinked(folder: Path) -> bool:
    """Whether ``folder`` is there; a link in it or in any parent is refused."""
    there = False
    for part in (folder, *folder.parents):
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
    head = f"{_HEADER}{done.commit}\n".encode()
    try:
        page, result = os.lstat(done.page), os.lstat(done.folder / RESULT)
        if _linked(page):
            return False
        if _linked(result) or not stat.S_ISDIR(result.st_mode):
            return False
        with open(done.page, "rb") as file:
            return file.read(len(head)) == head
    except OSError:
        return False


def _line(value: object, code: str) -> str:
    """Caller text as one printable line, so it can never forge another line of the page."""
    if type(value) is not str or len(value) > MAX_TEXT:
        raise DeliverRefused(code, "not a text within the cap")
    line = " ".join("".join(char if char.isprintable() else " " for char in value).split())
    if not line:
        raise DeliverRefused(code, "empty text")
    return line


def _page(commit: str, brief: object, checks: object, how_to_run: object) -> str:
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
        lines.append(f"     Sonuç: {_verdict(example.manual, result)}")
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


def _verdict(manual: bool, result: CheckResult | None) -> str:
    """One line in our own words; only a finished, readable, green run is called passed."""
    if manual:
        return "SEN BAKACAKSIN, bu örnek elle kontrol edilir."
    if result is None:
        return "ÇALIŞTIRILMADI, bu örnek kontrol edilmedi."
    if result.timed_out or result.exit_code is None:
        return "GEÇMEDİ, kontrol süresi içinde bitmedi."
    if result.exit_code != 0:
        return f"GEÇMEDİ, kontrol {result.exit_code} koduyla bitti."
    unclear = "BELİRSİZ, kontrol bitti ama çıktısı örneğin geçtiğini göstermiyor."
    if result.truncated:
        return unclear
    if result.runner is not None:
        output = result.stdout + result.stderr
        try:
            parsed = parse_output(output, result.runner)
        except ValueError:
            return unclear
        if not parsed.total or parsed.failed_ids or _UNPROVEN.search(output):
            return unclear
    return "GEÇTİ."
