"""The card for manual examples: accept or reject one exact result (AC7ACCEPTCARD1).

Some acceptance examples only a human can check. This module makes the card that asks
for them and turns the tap into an Answer for the step that finishes the run:

- ask_card gives the kind, text, ref and hash that the card flow needs to show a card;
- accept_action is the action behind KIND in the card flow; it runs on an accept only;
- rejection gives the answer of a rejected card. The flow runs no action on a reject,
  so the caller asks for it and hands it on.

The hash binds the run, the plan, the brief, the result commit and the listed example
numbers. After the tap the result is read again, and a card for any other result is
refused. KIND is not one of the kinds a phone may approve, so the tap check of the
flow takes it from the PC only.

The flow has a length limit for a card and refuses a longer one. Then ask for fewer
examples with one card. An Answer names the examples of its own card only; the caller
adds up the cards of one result.

Pure: it keeps nothing, writes nothing and grants nothing. Not wired yet.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import hashlib
import json
import re

from jarvis.clarify import ProjectBrief
from jarvis.work_contract import contract
from jarvis.work_plan import Refusal

KIND = "accept_result"  # must stay out of the kinds that a phone may approve

_TAG = "jarvis-accept-card-v1"
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_HASH = re.compile(r"[0-9a-f]{64}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
# Printable for Python, but nothing is seen on a card, and the card refuses them.
_UNSEEN = re.compile("[\u034f\u115f\u1160\u3164\uffa0\u17b4\u17b5\u180b-\u180f\ufe00-\ufe0f"
                     "\U000e0100-\U000e01ef]")


@dataclass(frozen=True, slots=True)
class Pending:
    """One result that waits for a human, as the run records it now."""

    run_id: str
    plan_hash: str
    brief_hash: str  # the recorded one; the brief below must match it
    commit: str  # the result commit on the run branch
    brief: ProjectBrief
    numbers: tuple[int, ...]  # the manual examples to ask for (ContractItem.number)


@dataclass(frozen=True, slots=True)
class AskCard:
    """What the card flow needs to create the card."""

    kind: str
    text: str
    ref: str
    ref_hash: str


@dataclass(frozen=True, slots=True)
class Answer:
    """What a human said about the listed examples of one exact result.

    One card names only its own examples. ``work_finish.finish_run`` takes this same
    class, but it wants every number accepted so far with every call.
    """

    run_id: str
    plan_hash: str
    brief_hash: str
    commit: str
    accepted: tuple[int, ...] = ()
    rejected: tuple[int, ...] = ()


def ask_card(pending: Pending) -> AskCard | Refusal:
    """Return the card for the listed manual examples of this result; never raises."""
    try:
        read = _read(pending)
        return read if type(read) is Refusal else read[0]
    except Exception as exc:  # noqa: BLE001 - fail closed
        return Refusal("unavailable", f"no card: {type(exc).__name__}")


def accept_action(
    current: Callable[[str], Pending | None],
    accept: Callable[[Answer], object],
) -> Callable[[str, str], bool | Refusal]:
    """Return the action for KIND: True only when ``accept`` took the answer.

    ``current`` reads the waiting result of a run again, None when nothing waits.
    ``accept`` records the answer and lets the run go on; only an exact True counts.
    The result can still change after the read here, so ``accept`` must compare the
    Answer with the run once more. The action itself never raises.
    """
    def action(ref: str, ref_hash: str) -> bool | Refusal:
        try:
            bound = _bound(current, ref, ref_hash)
            if type(bound) is Refusal:
                return bound
            pending, numbers = bound
            if accept(_answer(pending, accepted=numbers)) is not True:
                return Refusal("not_accepted", "the run did not take the answer")
            return True
        except Exception as exc:  # noqa: BLE001 - fail closed
            return Refusal("unavailable", f"the accept stopped: {type(exc).__name__}")
    return action


def rejection(
    current: Callable[[str], Pending | None], ref: str, ref_hash: str,
) -> Answer | Refusal:
    """Return the answer for a card that was rejected; never raises.

    Call it only after the flow says that the card was rejected. It accepts nothing,
    so it cannot finish a run.
    """
    try:
        bound = _bound(current, ref, ref_hash)
        return bound if type(bound) is Refusal else _answer(bound[0], rejected=bound[1])
    except Exception as exc:  # noqa: BLE001 - fail closed
        return Refusal("unavailable", f"no answer: {type(exc).__name__}")


def _bound(current, ref, ref_hash) -> tuple[Pending, tuple[int, ...]] | Refusal:
    """The result a card was made for, if it is still the one that waits."""
    if type(ref) is not str or not _RUN_ID.fullmatch(ref):  # it goes to the reader
        return Refusal("input", "invalid run id")
    pending = current(ref)
    if pending is None:
        return Refusal("not_waiting", "the run waits for no answer")
    read = _read(pending)
    if type(read) is Refusal:
        return read
    card, numbers = read
    if type(ref_hash) is not str or (card.ref, card.ref_hash) != (ref, ref_hash):
        return Refusal("stale_card", "the card is for another result")
    return pending, numbers


def _answer(pending: Pending, **said: tuple[int, ...]) -> Answer:
    return Answer(pending.run_id, pending.plan_hash, pending.brief_hash, pending.commit, **said)


def _read(pending: Pending) -> tuple[AskCard, tuple[int, ...]] | Refusal:
    """Check the result and return its card with the listed numbers, in order."""
    if type(pending) is not Pending:
        return Refusal("input", "expected a Pending result")
    if type(pending.run_id) is not str or not _RUN_ID.fullmatch(pending.run_id):
        return Refusal("input", "invalid run id")
    if type(pending.plan_hash) is not str or not _HASH.fullmatch(pending.plan_hash):
        return Refusal("input", "invalid plan hash")
    if type(pending.commit) is not str or not _COMMIT.fullmatch(pending.commit):
        return Refusal("input", "invalid result commit")
    read = contract(pending.brief)
    if type(read) is Refusal:
        return read
    if type(pending.brief_hash) is not str or pending.brief_hash != read.digest:
        return Refusal("brief", "this is not the brief of the run")
    if type(pending.numbers) is not tuple or any(type(n) is not int for n in pending.numbers):
        return Refusal("input", "the example numbers must be a tuple of int")
    if not pending.numbers:
        return Refusal("no_examples", "the card lists no example")
    manual = {item.number: item for item in read.items if item.manual}
    if not manual.keys() >= set(pending.numbers):
        return Refusal("not_manual", "the card lists an example that is not manual")

    numbers = tuple(sorted(set(pending.numbers)))
    lines = ["Bu sonucu kabul et ya da reddet.", f"commit: {pending.commit}",
             "Elle bakılacak örnekler:"]
    for number in numbers:
        lines.append(f"{number}. {_one_line(manual[number].text)}")
        if manual[number].check.strip():
            lines.append(f"   nasıl: {_one_line(manual[number].check)}")
    lines.append("Cevap yalnız bu commit ve bu örnekler için geçerlidir.")
    # The brief hash covers the text of every example, so the numbers are enough here.
    bound = json.dumps([_TAG, pending.run_id, pending.plan_hash, read.digest, pending.commit, numbers])
    ref_hash = hashlib.sha256(bound.encode("utf-8")).hexdigest()
    return AskCard(KIND, "\n".join(lines), pending.run_id, ref_hash), numbers


def _one_line(text: str) -> str:
    """Escape line breaks and everything unseen, so no example can forge a line.

    The backslash is escaped too: a typed \\n must not look like a line break.
    """
    return "".join(c if c.isprintable() and c != "\\" and not _UNSEEN.match(c)
                   else c.encode("unicode_escape").decode("ascii") for c in text.strip())
