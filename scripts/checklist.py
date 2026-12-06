"""Change-triggered checklist (KONTROLLISTE1R).

dev/checklist/triggers.json maps file globs to LESSONS items. The conveyor
appends the items whose globs hit a slice's owned files to the dispatched
prompt. Pure: reads one file, no network, no model. No public function raises;
a bad file is a Refused record.
"""
import fnmatch
import json
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path, PurePath

PATH = "dev/checklist/triggers.json"
MAX_BYTES = 64 * 1024
MAX_ITEMS = 40
MAX_TEXT = 200
KEYS = frozenset({"id", "globs", "text", "source"})
ID_RE = re.compile(r"CK[0-9]{2}")
HEADER = "KONTROL (değişikliğe göre):"
MISSING = "missing"
BOMS = (b"\xef\xbb\xbf", b"\xff\xfe", b"\xfe\xff")


@dataclass(frozen=True)
class Item:
    id: str
    globs: tuple
    text: str
    source: str


@dataclass(frozen=True)
class Refused:
    reason: str


class _Bad(Exception):
    pass


def _pairs(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise _Bad("duplicate key")
    return dict(pairs)


def _constant(name):
    raise _Bad("non-finite number")


def _clean(s):
    # "no control characters": Cc, Cf (bidi, zero-width), Cs, Co, Cn and line/paragraph separators.
    return isinstance(s, str) and bool(s) and not any(
        unicodedata.category(ch)[0] == "C" or unicodedata.category(ch) in ("Zl", "Zp") for ch in s)


def _glob_ok(g):
    if not _clean(g) or g[0] in "/\\" or ":" in g:
        return False
    return ".." not in re.split(r"[\\/]", g)


def _item(i, raw, seen):
    if not isinstance(raw, dict) or set(raw) != KEYS:
        raise _Bad(f"item {i}: keys must be exactly {sorted(KEYS)}")
    cid = raw["id"]
    if not isinstance(cid, str) or not ID_RE.fullmatch(cid):
        raise _Bad(f"item {i}: id must match CK[0-9]{{2}}")
    if cid in seen:
        raise _Bad(f"item {i}: duplicate id")
    seen.add(cid)
    for key in ("text", "source"):
        v = raw[key]
        if not _clean(v) or len(v) > MAX_TEXT:
            raise _Bad(f"{cid}: {key} must be 1-{MAX_TEXT} chars without control characters")
    globs = raw["globs"]
    if not isinstance(globs, list) or not globs or not all(_glob_ok(g) for g in globs):
        raise _Bad(f"{cid}: globs must be a non-empty list of relative globs")
    return Item(cid, tuple(globs), raw["text"], raw["source"])


def load(path):
    """Items (tuple of Item) or Refused(reason); never raises. Byte-level checks first."""
    if not isinstance(path, (str, PurePath)):  # an int would be opened (and closed) as a file descriptor
        return Refused("unreadable")
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_BYTES + 1)
    except FileNotFoundError:
        return Refused(MISSING)
    except (OSError, TypeError, ValueError):
        return Refused("unreadable")
    if len(data) > MAX_BYTES:
        return Refused(f"larger than {MAX_BYTES} bytes")
    if data.startswith(BOMS):
        return Refused("byte order mark")
    try:
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_constant)
        if not isinstance(doc, list) or len(doc) > MAX_ITEMS:
            raise _Bad(f"top level must be a list of at most {MAX_ITEMS} items")
        seen = set()
        return tuple(_item(i, raw, seen) for i, raw in enumerate(doc))
    except UnicodeDecodeError:
        return Refused("not UTF-8")
    except _Bad as e:
        return Refused(str(e))
    except (ValueError, RecursionError):
        return Refused("not valid JSON")


def _valid(i):
    return (isinstance(i, Item) and _clean(i.id) and _clean(i.text)
            and isinstance(i.globs, (list, tuple)) and all(_glob_ok(g) for g in i.globs))


def match(items, files):
    """Items whose globs hit any of files, ordered by id."""
    # shortcut: an owned entry that is itself a glob only hits by literal fnmatch; expand globs if lanes start owning them.
    if not isinstance(items, (list, tuple)) or not isinstance(files, (list, tuple)):
        return ()
    names = [f.replace("\\", "/") for f in files if isinstance(f, str)]
    hits = [i for i in items if _valid(i) and any(
        fnmatch.fnmatchcase(n, g.replace("\\", "/")) for g in i.globs for n in names)]
    return tuple(sorted(hits, key=lambda i: i.id))


def block(matched):
    """The prompt block for matched items; "" when nothing matched."""
    good = [i for i in matched if _valid(i)] if isinstance(matched, (list, tuple)) else []
    if not good:
        return ""
    return HEADER + "\n" + "\n".join(f"{i.id}: {i.text}" for i in good)


def inject(root, text, files, refused):
    """text plus the block for files; text unchanged when nothing hits.

    A missing triggers file is silent; a present but refused one calls refused(reason) once.
    """
    if not isinstance(text, str) or not isinstance(root, (str, PurePath)):
        return text
    if HEADER in text:  # already carries a block: an INT -R/-S re-run is built from its parent's started prompt
        return text
    items = load(Path(root) / PATH)
    if isinstance(items, Refused):
        if items.reason != MISSING and callable(refused):
            try:
                refused(items.reason)
            except Exception:  # the callback is the caller's; inject still never raises
                pass
        return text
    b = block(match(items, files))
    return text.rstrip("\n") + "\n\n" + b + "\n" if b else text
