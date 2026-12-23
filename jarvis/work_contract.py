"""The recorded brief as a numbered contract, and what a plan leaves out (AC7CONTRACT1).

Pure: it runs no check, reads no file and grants nothing. Each example that is not
manual has a reserved check id by its position. A plan covers the example when it
has a check with that id and a slice uses it, so the Plan schema and hash stay as
they are.

A matching id does not prove that the check tests the example. That is why
contract_text shows the example and the command together for a human to compare.
"""

from __future__ import annotations

from dataclasses import dataclass
import shlex

from jarvis.clarify import MAX_EXAMPLES, AcceptanceExample, ProjectBrief, brief_hash
from jarvis.work_plan import Plan, Refusal

CHECK_ID_PREFIX = "contract-"


@dataclass(frozen=True)
class ContractItem:
    number: int  # position among all examples, manual ones included; starts at 1
    text: str
    check: str  # how the user asked to check it: free text, never a command
    manual: bool
    check_id: str  # empty for a manual example: no plan can cover it


@dataclass(frozen=True)
class Contract:
    digest: str  # brief_hash of the brief the items were read from
    items: tuple[ContractItem, ...]


def _well_formed(example) -> bool:
    return (type(example) is AcceptanceExample
            and type(example.text) is str and type(example.check) is str
            and type(example.manual) is bool
            and bool(example.text.strip())
            and (example.manual or bool(example.check.strip())))


def contract(brief: ProjectBrief) -> Contract | Refusal:
    """Return the numbered contract items of a recorded brief."""
    if type(brief) is not ProjectBrief:
        return Refusal("input", "expected a ProjectBrief")
    examples = brief.acceptance_examples
    if type(examples) is not tuple:
        return Refusal("input", "acceptance_examples must be a tuple")
    if not examples:
        # An empty contract would read as "everything is covered".
        return Refusal("no_examples", "the brief has no acceptance example")
    if len(examples) > MAX_EXAMPLES:
        return Refusal("too_many_examples", f"at most {MAX_EXAMPLES} examples")
    items = []
    for number, example in enumerate(examples, 1):
        if not _well_formed(example):
            return Refusal("bad_example", f"example {number} is malformed")
        # manual wins over a check text, as in the read-back of the brief
        items.append(ContractItem(number, example.text, example.check, example.manual,
                                  "" if example.manual else f"{CHECK_ID_PREFIX}{number}"))
    try:
        digest = brief_hash(brief)
    except (TypeError, ValueError, RecursionError):
        return Refusal("input", "the brief cannot be hashed")
    return Contract(digest, tuple(items))


def _commands(plan) -> dict[str, tuple[str, ...]] | Refusal:
    """Map the id of each check that a slice uses to its argv."""
    if type(plan) is not Plan:
        return Refusal("input", "expected a Plan")
    checks = {check.check_id: check.argv for check in plan.checks}
    if len(checks) != len(plan.checks):
        # Two commands with one id: the text could show the one that does not run.
        return Refusal("duplicate_check", "the plan has a check id more than once")
    used = {check_id for piece in plan.slices for check_id in piece.check_ids}
    return {check_id: argv for check_id, argv in checks.items() if check_id in used}


def uncovered(brief: ProjectBrief, plan: Plan) -> tuple[ContractItem, ...] | Refusal:
    """Return the items the plan does not cover, in order.

    Manual items are not in the result, because no plan can cover them; read them
    from contract(brief).items. An empty result does not mean they are done.
    """
    read = contract(brief)
    if type(read) is Refusal:
        return read
    commands = _commands(plan)
    if type(commands) is Refusal:
        return commands
    return tuple(item for item in read.items
                 if not item.manual and item.check_id not in commands)


def _one_line(text: str) -> str:
    """Escape line breaks and invisible characters, so no text can forge a line.

    The backslash is escaped too: a typed \\n must not look like a line break.
    """
    return "".join(c if c.isprintable() and c != "\\"
                   else c.encode("unicode_escape").decode("ascii") for c in text.strip())


def contract_text(brief: ProjectBrief, plan: Plan) -> str | Refusal:
    """Return the text a human reads: each example with its command, or "manual".

    A command has its own label, so no command can look like one of the check notes.
    """
    read = contract(brief)
    if type(read) is Refusal:
        return read
    commands = _commands(plan)
    if type(commands) is Refusal:
        return commands
    lines = []
    for item in read.items:
        lines.append(f"{item.number}. {_one_line(item.text)}")
        if item.check.strip():
            lines.append(f"   asked: {_one_line(item.check)}")
        if item.manual:
            lines.append("   check: manual")
        elif item.check_id in commands:
            lines.append(f"   command: {_one_line(shlex.join(commands[item.check_id]))}")
        else:
            lines.append("   check: NOT COVERED by the plan")
    return "\n".join(lines)
