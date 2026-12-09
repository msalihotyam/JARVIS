"""REMAININGCLI1: replace the Kalanlar list (talk/state/remaining.json), decision K12.

python scripts/remaining_set.py --root <jarvis root> --in <file.json | ->
python scripts/remaining_set.py --root <jarvis root> --show

Input is {"title": str, "rows": [{"part", "work", "status", "tone"}]} (exactly these keys).
The full document ({"v": 1, "updated": now, ...}) is checked with the face reader's rules
(jarvis.face.remaining) and written through the TALKREMAIN1 writer (jarvis.talk_remaining, atomic).
Exit 0 written or shown; exit 1 refused with a one-line reason and nothing written.
main() never raises; only --show prints row text.
"""

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from jarvis import talk_remaining  # noqa: E402
from jarvis.face import remaining  # noqa: E402

INPUT_KEYS = frozenset({"title", "rows"})


def _state_dir(root):
    """<root>/talk/state as a string when root is an existing directory holding talk/state, else None."""
    try:
        base = Path(root).resolve(strict=True)
        state = base / "talk" / "state"
        return str(state) if base.is_dir() and state.is_dir() else None
    except Exception:  # a bad path, a NUL, a loop: refused
        return None


def _read(source, stdin):
    """At most MAX_BYTES + 1 bytes from the file or stdin ("-"); None when unreadable."""
    try:
        if source == "-":
            return stdin.read(remaining.MAX_BYTES + 1)
        with open(source, "rb") as handle:
            return handle.read(remaining.MAX_BYTES + 1)
    except Exception:
        return None


def document(data, now):
    """The full file document for input bytes, or a refusal reason string (the reader's rules)."""
    if type(data) is not bytes:
        return "input"
    if len(data) > remaining.MAX_BYTES:
        return "too_large"
    try:  # same parse as the reader: bad UTF-8, bad JSON, duplicate keys, NaN, deep nesting
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=remaining._pairs, parse_constant=remaining._constant)
    except Exception:
        return "malformed"
    if not remaining._has_keys(raw, INPUT_KEYS):
        return "malformed"
    doc = {"v": 1, "title": raw["title"], "updated": now, "rows": raw["rows"]}
    return doc if remaining._valid(doc) else "malformed"


def _say(text):
    # the console may be cp1252: unencodable characters become "?" instead of raising
    encoding = getattr(sys.stdout, "encoding", None) or "utf-8"
    print(text.encode(encoding, "replace").decode(encoding))


def _show(state, now):
    doc, problem = remaining.load_doc(state)
    if problem == "missing":
        _say("liste yok")
        return 0
    if problem:
        _say(f"refused: {problem}")
        return 1
    for row in remaining.to_view(doc, now)["rows"]:
        _say(f"{row['part']} · {row['status']} · {row['work']}")
    return 0


def _set(state, source, stdin, now):
    doc = document(_read(source, stdin), now)
    if type(doc) is str:
        _say(f"refused: {doc}")
        return 1
    # F1: the same cross-process lock the face's add/remove hold, so neither overwrites the other's row
    result = talk_remaining.with_lock(state, lambda: talk_remaining.write(state, doc["title"], doc["rows"], now))
    if isinstance(result, talk_remaining.Refused):
        _say(f"refused: {result.reason}")
        return 1
    _say(f"written: {result.bytes} bytes")
    return 0


def main(argv=None, stdin=None, now=None):
    """Run the command; returns the exit code. Never raises."""
    try:
        parser = argparse.ArgumentParser(prog="remaining_set.py", description="Replace or show the Kalanlar list.")
        parser.add_argument("--root", required=True)
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument("--in", dest="source")
        action.add_argument("--show", action="store_true")
        try:
            args = parser.parse_args(argv)
        except SystemExit as exc:  # usage error or --help
            return 0 if exc.code == 0 else 1
        state = _state_dir(args.root)
        if state is None:
            _say("refused: root")
            return 1
        now = int(time.time()) if now is None else now
        if args.show:
            return _show(state, now)
        return _set(state, args.source, sys.stdin.buffer if stdin is None else stdin, now)
    except Exception:
        try:
            _say("refused: error")
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
