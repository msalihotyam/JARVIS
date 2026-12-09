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
    _proposals: object = None  # REMAININGADD1: a Cached of {"items": [...]}, or None
    inbox_dir: object = None
    state_dir: object = None
    item_id: object = None  # REMAININGADD1Q: proposals.item_id, so each remaining row carries its id

    def snapshot(self) -> dict:
        out = {
            "board": pane_values.board(self._board.get()),
            "remaining": self._with_ids(pane_values.remaining(self._remaining.get().get("doc"))),
            "topics": pane_values.topics(self._topics.get()),
        }
        if self._proposals is not None:
            items = pane_values.proposals(self._proposals.get().get("items"))
            if items:
                out["proposals"] = items  # REMAININGADD1: present only when non-empty
        return out

    def _with_ids(self, doc):
        """REMAININGADD1Q: add the row item ids (port.present splits them off); left out on any doubt."""
        if doc is None or not doc["rows"] or self.item_id is None:
            return doc
        try:
            ids = [self.item_id(row) for row in doc["rows"]]
        except Exception:
            return doc
        return {**doc, "ids": ids} if len(pane_values.remaining_ids(ids)) == len(ids) else doc

    def reload_remaining(self):
        """REMAININGADD1: the next snapshot rereads remaining.json (after a view edit)."""
        try:
            self._remaining._last_attempt = None
        except Exception:
            pass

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


def make(board_load, topics_load, state_dir, clock, proposals_load=None, inbox_dir=None,
         item_id=None) -> Feed | Refused:
    """Build the feeder without reading its sources."""
    try:
        if not (callable(board_load) and callable(topics_load) and callable(clock)
                and isinstance(state_dir, (str, os.PathLike)) and (item_id is None or callable(item_id))):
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
        caches = [board_cache, topics_cache, remaining_cache]
        proposals_cache = None
        if proposals_load is not None:  # REMAININGADD1: the deferred inbox proposals
            if not callable(proposals_load):
                return Refused("argument")
            proposals_cache = cached_source.make(lambda: {"items": proposals_load()}, clock, 5, {"items": []})
            caches.append(proposals_cache)
        if all(isinstance(cache, cached_source.Cached) for cache in caches):
            return Feed(board_cache, topics_cache, remaining_cache, proposals_cache, inbox_dir, state_dir, item_id)
    except Exception:
        pass
    return Refused("argument")
