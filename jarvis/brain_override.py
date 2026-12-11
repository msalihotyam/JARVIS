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
# Same ladder settings.CLAUDE_EFFORT_VALUES admits (brain_session validates against it).
EFFORT_LADDER = ("low", "medium", "high", "xhigh", "max")
SCOPES = ("turn", "persistent")
ORIGIN_PC = "pc"  # local window / control path; set by the service, never by the payload
MAX_MODEL_CHARS = 64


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


def _amount(value: Any) -> float | None:
    """A positive finite number, else None (bool, str, NaN, inf, -0.0, 10**400 refused)."""
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) and number > 0 else None


def _check(model: Any, effort: Any, budget: Any, ceiling: float) -> Refused | None:
    if type(model) is not str or len(model) > MAX_MODEL_CHARS or model not in MODEL_ALLOWLIST:
        return Refused("unknown_model")
    if effort is not None and (type(effort) is not str or effort not in EFFORT_LADDER):
        return Refused("bad_effort")
    amount = _amount(budget)
    if amount is None:
        return Refused("budget_not_positive")
    if amount > ceiling:
        return Refused("budget_over_ceiling")
    return None


def resolve(base: Any, override: Any, ceiling_usd: Any, origin: Any, at_boundary: Any) -> Effective | Refused:
    """The effective settings for the next turn, or a typed refusal; never a silent clamp."""
    ceiling = _amount(ceiling_usd)
    if ceiling is None:  # a NaN/inf ceiling would admit any budget
        return Refused("budget_over_ceiling")
    model = base.model if isinstance(base, Effective) else None
    effort = base.effort if isinstance(base, Effective) else None
    budget = base.budget_usd if isinstance(base, Effective) else None
    refused = _check(model, effort, budget, ceiling)
    if refused is not None:
        return refused
    current = Effective(model, effort, float(budget), "base")
    if override is None:
        return current
    # Origin first: a brain gets the same answer whatever fields it sends.
    if type(origin) is not str or origin != ORIGIN_PC:
        return Refused("override_origin")
    if not isinstance(override, Override):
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


def consume_turn_scope(state: Any) -> Override | None:
    """The override slot after a turn ends: "turn" expires, "persistent" stays, garbage drops."""
    if isinstance(state, Override) and state.scope == "persistent":
        return state
    return None
