"""Supply the face gate with cached, canonical pane values."""

import dataclasses
import os

from jarvis.face import cached_source, pane_values, remaining


@dataclasses.dataclass(frozen=True)
class Refused:
    reason: str


@dataclasses.dataclass(frozen=True, slots=True)
class Feed:
    _board: cached_source.Cached
    _topics: cached_source.Cached
    _remaining: cached_source.Cached

    def snapshot(self) -> dict:
        return {
            "board": pane_values.board(self._board.get()),
            "remaining": pane_values.remaining(self._remaining.get().get("doc")),
            "topics": pane_values.topics(self._topics.get()),
        }

    def counters(self) -> dict:
        counts = {}
        for name, cache in (("board", self._board), ("topics", self._topics), ("remaining", self._remaining)):
            stats = cache.counters()
            counts[name] = {"loads": stats["loads"], "failures": stats["failures"]}
        return counts


def _load_mapping(load):
    value = load()
    # The cache accepts dicts. Adapt other mappings and let it reject non-mappings.
    return dict(value) if hasattr(value, "keys") else value


def make(board_load, topics_load, state_dir, clock) -> Feed | Refused:
    """Build the feeder without reading its sources."""
    try:
        if not (callable(board_load) and callable(topics_load) and callable(clock)
                and isinstance(state_dir, (str, os.PathLike))):
            return Refused("argument")

        def load_remaining():
            doc, problem = remaining.load_doc(state_dir)
            if problem and problem != "missing":
                raise ValueError
            return {"doc": doc}

        board_cache = cached_source.make(lambda: _load_mapping(board_load), clock, 30, {}, max_age=900)
        topics_cache = cached_source.make(lambda: _load_mapping(topics_load), clock, 5,
                                          {"group": "", "topics": []}, max_age=300)
        remaining_cache = cached_source.make(load_remaining, clock, 10, {"doc": None})
        if all(isinstance(cache, cached_source.Cached) for cache in (board_cache, topics_cache, remaining_cache)):
            return Feed(board_cache, topics_cache, remaining_cache)
    except Exception:
        pass
    return Refused("argument")
