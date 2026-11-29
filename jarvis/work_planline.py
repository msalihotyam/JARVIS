"""Weekly usage arithmetic with a Thursday 22:00 Europe/Istanbul reset (UTC+03:00 fixed)."""

import math
from dataclasses import dataclass


WINDOW_SECONDS = 604800
RESET_WEEKDAY = 3
RESET_HOUR = 22
TZ_MINUTES = 180
CAP = 95.0
MARGIN = 3.0

# Unix epoch day zero was Thursday (weekday 3).
_RESET_OFFSET = (RESET_WEEKDAY - 3) * 86400 + RESET_HOUR * 3600 - TZ_MINUTES * 60
_MAX_NOW = 4102444800
_CAP_TENTHS = int(CAP * 10)


@dataclass(frozen=True)
class Refused:
    reason: str


def _bounded_number(value: object, maximum: int) -> int | float | None:
    value_type = type(value)
    if value_type is bool:
        return None
    # Use the built-in numeric value without invoking subclass overrides.
    if issubclass(value_type, int):
        value = int.__int__(value)
    elif issubclass(value_type, float):
        value = float.__float__(value)
    else:
        return None
    return value if 0 <= value <= maximum else None


def _window_start(now: int | float) -> int:
    weeks = (int(now) - _RESET_OFFSET) // WINDOW_SECONDS
    return _RESET_OFFSET + weeks * WINDOW_SECONDS


def _elapsed_ratio(now: int | float) -> tuple[int, int]:
    numerator, denominator = now.as_integer_ratio()
    return numerator - _window_start(now) * denominator, denominator


def _line_tenths(now: int | float) -> int:
    elapsed, denominator = _elapsed_ratio(now)
    return min(_CAP_TENTHS, 1000 * elapsed // (WINDOW_SECONDS * denominator))


def window_start(now: object) -> int | Refused:
    """Return the most recent reset as UTC epoch seconds."""
    now = _bounded_number(now, _MAX_NOW)
    return Refused("now") if now is None else _window_start(now)


def line(now: object) -> float | Refused:
    """Return the capped plan percentage, floored to a tenth."""
    now = _bounded_number(now, _MAX_NOW)
    return Refused("now") if now is None else _line_tenths(now) / 10


def status(usage_pct: object, now: object) -> dict[str, float | str | None] | Refused:
    """Compare usage with the current plan percentage."""
    now = _bounded_number(now, _MAX_NOW)
    if now is None:
        return Refused("now")
    tenths = _line_tenths(now)
    line_pct = tenths / 10
    usage = _bounded_number(usage_pct, 200)
    if usage is None:
        return {"line": line_pct, "delta": None, "band": "unknown"}

    # Subtract in tenths so the plan percentage retains its exact decimal value.
    scaled_delta = usage * 10 - tenths
    magnitude = abs(scaled_delta)
    whole = math.floor(magnitude)
    rounded = whole + (magnitude - whole >= 0.5)
    delta = (-rounded if scaled_delta < 0 else rounded) / 10
    if usage >= CAP:
        band = "stop"
    elif delta > MARGIN:
        band = "over"
    elif delta < -MARGIN:
        band = "under"
    else:
        band = "on"
    return {"line": line_pct, "delta": delta, "band": band}


def projected(usage_pct: object, now: object) -> float | None | Refused:
    """Extrapolate weekly usage once at least one hour has elapsed."""
    now = _bounded_number(now, _MAX_NOW)
    if now is None:
        return Refused("now")
    usage = _bounded_number(usage_pct, 200)
    elapsed, elapsed_denominator = _elapsed_ratio(now)
    if usage is None or elapsed < 3600 * elapsed_denominator:
        return None

    usage_tenths, usage_denominator = (usage * 10).as_integer_ratio()
    tenths = (usage_tenths * WINDOW_SECONDS * elapsed_denominator
              // (usage_denominator * elapsed))
    return min(999.0, tenths / 10)
