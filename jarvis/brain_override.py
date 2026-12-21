"""BRAINOVR1A: the pure decision of the next brain turn's model / effort / budget.

Inputs: the base config, Salih's override, Salih's per-turn ceiling, the origin the
service stamped on the override, and whether the caller stands at a turn boundary.
No I/O, no clock, no state of its own; wiring (control path, ledger, session) is a
later slice. Persona is not a field here on purpose (K130).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

# The only concrete model id the brain config sets (brain_runtime.MODEL). The model
# catalog is discovered at run time and holds no fixed ids, so nothing else is admitted.
MODEL_ALLOWLIST = ("claude-fable-5-2",)
# Same ladder settings.CLAUDE_EFFORT_VALUES admits (the brain session config validates against it).
EFFORT_LADDER = ("low", "medium", "high", "xhigh", "max")
SCOPES = ("turn", "persistent")
ORIGIN_PC = "pc"  # local window / control path; set by the service, never by the payload
MAX_MODEL_CHARS = 64
# BRAINPICK1: the brain pick's own allowlist; _check / MODEL_ALLOWLIST (cap_card's) stay as they were.
FAMILIES = ("fable", "opus", "sonnet", "haiku")
_ALIAS_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")


@dataclass(frozen=True)
class Override:
    model: str | None = None  # None: keep the base value
    effort: str | None = None
    budget_usd: float | None = None
    scope: str = "turn"


@dataclass(frozen=True)
class Effective:
    model: str
    effort: str | None
    budget_usd: float
    applied_from: str = "base"  # base | override_turn | override_persistent


@dataclass(frozen=True)
class Refused:
    reason: str


def _amount(value: Any) -> int | float | None:
    """The value itself when a positive finite number, else None (bool, str, NaN, inf, -0.0, 10**400 refused).

    The original int is kept: int/float comparison is exact, float(int) rounds above 2**53.
    """
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return value if math.isfinite(number) and number > 0 else None


def _check(model: Any, effort: Any, budget: Any, ceiling: int | float) -> Refused | None:
    if type(model) is not str or len(model) > MAX_MODEL_CHARS or model not in MODEL_ALLOWLIST:
        return Refused("unknown_model")
    if effort is not None and (type(effort) is not str or effort not in EFFORT_LADDER):
        return Refused("bad_effort")
    amount = _amount(budget)
    if amount is None or float(amount) != amount:  # Effective stores a float: refuse, never round
        return Refused("budget_not_positive")
    if amount > ceiling:
        return Refused("budget_over_ceiling")
    return None


def resolve(base: Any, override: Any, ceiling_usd: Any, origin: Any, at_boundary: Any) -> Effective | Refused:
    """The effective settings for the next turn, or a typed refusal; never a silent clamp."""
    ceiling = _amount(ceiling_usd)
    if ceiling is None:  # a NaN/inf ceiling would admit any budget
        return Refused("budget_over_ceiling")
    # Exact type() checks: isinstance raises on an expired weakref.proxy, and subclasses are not trusted.
    exact = type(base) is Effective
    model = base.model if exact else None
    effort = base.effort if exact else None
    budget = base.budget_usd if exact else None
    refused = _check(model, effort, budget, ceiling)
    if refused is not None:
        return refused
    current = Effective(model, effort, float(budget), "base")
    if override is None:
        return current
    # Origin first: a brain gets the same answer whatever fields it sends.
    if type(origin) is not str or origin != ORIGIN_PC:
        return Refused("override_origin")
    if type(override) is not Override:
        return Refused("bad_scope")
    if type(override.scope) is not str or override.scope not in SCOPES:
        return Refused("bad_scope")
    new_model = model if override.model is None else override.model
    new_effort = effort if override.effort is None else override.effort
    new_budget = budget if override.budget_usd is None else override.budget_usd
    refused = _check(new_model, new_effort, new_budget, ceiling)
    if refused is not None:
        return refused
    if at_boundary is not True:  # pending: a running turn never changes
        return current
    return Effective(new_model, new_effort, float(new_budget), "override_" + override.scope)


def _efforts(model: str, catalog: Any) -> tuple[str, ...] | None:
    """The efforts a model admits: its catalog row's (ladder values only), else the ladder for a family; None: unknown."""
    if type(catalog) in (list, tuple):
        for row in catalog:
            if type(row) is dict and type(row.get("id")) is str and row.get("id") == model:
                got = row.get("efforts")
                return tuple(e for e in got if type(e) is str and e in EFFORT_LADDER) if type(got) in (list, tuple) else ()
    return EFFORT_LADDER if model in FAMILIES else None


def choose(model: Any, effort: Any, catalog: Any = None) -> tuple[str, str | None] | Refused:
    """BRAINPICK1: (alias, effort) for the brain's --model/--effort, or a typed refusal (the default then stays).

    Admitted: the four family aliases, plus the alias ids of injected catalog rows (model_catalog shape). A full
    claude-* id, "default" or any char outside lowercase/digit/./- is refused: the CLI resolves an alias itself."""
    if (type(model) is not str or not model or len(model) > MAX_MODEL_CHARS or model == "default"
            or model.startswith("claude-") or not set(model) <= _ALIAS_CHARS):
        return Refused("unknown_model")
    efforts = _efforts(model, catalog)
    if efforts is None:
        return Refused("unknown_model")
    if effort is not None and (type(effort) is not str or effort not in efforts):
        return Refused("bad_effort")
    return model, effort


def consume_turn_scope(state: Any) -> Override | None:
    """The override slot after a turn ends: "turn" expires, "persistent" stays, garbage drops."""
    # Same exact checks as resolve: a str-subclass scope or an Override subclass drops.
    if type(state) is Override and type(state.scope) is str and state.scope == "persistent":
        return state
    return None
