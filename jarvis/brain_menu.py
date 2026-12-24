"""BRAINMENU1: which efforts each model family offers, read from the cached model catalog.

brain_override.choose takes the whole effort ladder for a family it has no catalog row for (CDX F1: haiku + max).
Here a family is offered only from its own rows: the alias row ("opus"), or when the CLI lists no alias for it, the
efforts that every "claude-<family>-*" row takes, since the catalog does not say which of them the alias starts.
Nothing here writes, starts a process or uses the network.
"""
import json
from pathlib import Path
from typing import Any

from jarvis import brain_override, model_catalog
from jarvis.brain_override import Refused

#: The largest catalog file that is read; the live one is a few KiB.
MAX_BYTES = 1 << 20


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """One JSON object; ValueError when a key is there twice, since json.loads would silently keep the last."""
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def rows(path: Any) -> list[dict[str, Any]]:
    """The Claude model rows of the catalog file at path; [] when it cannot be read. Never raises.

    A file over MAX_BYTES or with a key twice in one object counts as unreadable; load() itself cannot tell."""
    try:
        with Path(path).open("rb") as file:
            raw = file.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            return []
        json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        return list(model_catalog.load(path)["claude"]["entry"]["models"])
    except Exception:  # noqa: BLE001 - load() still raises on a bad path type, deep nesting or a foreign models value
        return []


def menu(catalog: Any) -> dict[str, tuple[str, ...]]:
    """{family: its efforts, lowest first} for the families that catalog (the list from rows()) names; never raises.

    () is a family that takes no effort setting; a missing key is a family the catalog does not offer.
    The first alias row decides alone: without an effort list its family is not offered, whatever other rows say.
    A subclass of dict or str counts as a row too: skipping it would let a later alias row decide."""
    if type(catalog) not in (list, tuple):
        return {}
    listed = [(str.__str__(dict.get(row, "id")), dict.get(row, "efforts")) for row in catalog
              if issubclass(type(row), dict) and issubclass(type(dict.get(row, "id")), str)]
    offered = {}
    for family in brain_override.FAMILIES:
        own = ([efforts for model, efforts in listed if model == family][:1]
               or [efforts for model, efforts in listed
                   if model.startswith("claude-%s-" % family) and type(efforts) in (list, tuple)])
        if own and type(own[0]) in (list, tuple):
            offered[family] = tuple(e for e in brain_override.EFFORT_LADDER if all(e in efforts for efforts in own))
    return offered


def choose(family: Any, effort: Any, catalog: Any) -> tuple[str, str | None] | Refused:
    """(family, effort) when the menu offers that pair, else Refused; effort None = the CLI's own default. Never raises."""
    offered = menu(catalog)
    if type(family) is not str or family not in offered:
        return Refused("unknown_model")
    if effort is not None and (type(effort) is not str or effort not in offered[family]):
        return Refused("bad_effort")
    return family, effort
