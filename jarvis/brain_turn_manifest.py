"""BRAINVIEWSRV1: the brain turn's attachment manifest, written before a turn and emptied after it.

The manifest sits at ``<service root>/talk/state/brain_turns/current.json`` and the files it names
under ``<service root>/data/talk_attachments``; both paths must be refused to the brain by its file
exclusions (checked like the tool call records), else brain_session.Refused("att_not_excluded").
The attachment source is injected: any object with ``for_entry(entry_id)`` answering records with
attachment_id, sha256, bytes, kind and rel_path. Only png, jpg (as "jpeg"), webp,
xlsx, docx, pdf and pptx enter (XLSXSRC1, OFFICESRC1: a file is listed, never viewable as an
image); every entry must pass
brain_view.parse_manifest. The only writes: the turns folder, one temp file in it and its replace
onto current.json. Nothing here raises; a failed write is one log line.
"""

import io
import json
import logging
import tempfile
from pathlib import Path

from jarvis import brain_fs, brain_session, brain_view

TURN_REL = "talk/state/brain_turns/current.json"
ATT_REL = "data/talk_attachments"
KIND_MAP = {"png": "png", "jpg": "jpeg", "webp": "webp"}  # the viewable kinds
FILE_KIND_MAP = {"xlsx": "xlsx",  # listed for brain_view.Viewer.read_xlsx only
                 "docx": "docx", "pdf": "pdf", "pptx": "pptx"}  # listed for brain_view.Viewer.read_text only
EMPTY = {"version": 1, "turn": "", "attachments": []}

_log = logging.getLogger(__name__)


def _excluded(root, rel, codes):
    try:
        refused = brain_fs.resolve(root, rel)
    except Exception:  # noqa: BLE001 - an unproven exclusion is no exclusion
        return False
    return type(refused) is brain_fs.Refusal and refused.code in codes


def _checked(service_root, codes):
    root = Path(str(service_root))
    if not all(_excluded(str(root), rel, codes) for rel in (TURN_REL, ATT_REL)):  # resolve takes a str root
        return brain_session.Refused("att_not_excluded")
    return str(root.joinpath(*TURN_REL.split("/"))), str(root.joinpath(*ATT_REL.split("/")))


def paths(service_root):
    """(manifest path, attachment root) or brain_session.Refused. At build time the service root may not
    exist yet (bad_root): nothing is made then, and prepare() checks again with the root in place."""
    try:
        return _checked(service_root, ("refused_name", "bad_root"))
    except Exception:  # noqa: BLE001
        return brain_session.Refused("att_not_excluded")


def _valid(doc):
    try:
        return brain_view.parse_manifest(json.dumps(doc).encode("utf-8")) is not None
    except Exception:  # noqa: BLE001
        return False


def _attachments(entry, source):
    try:
        records = list(source.for_entry(entry))
    except Exception as exc:  # noqa: BLE001 - a broken source is a turn without images
        _log.warning("brain turn attachments unreadable (%s)", type(exc).__name__)
        return []
    items, seen = [], set()
    for rec in records:
        kind = getattr(rec, "kind", None)
        kind = (KIND_MAP | FILE_KIND_MAP).get(kind) if type(kind) is str else None
        if kind is None or len(items) >= brain_view.MAX_ATTACHMENTS:
            continue
        item = {"id": getattr(rec, "attachment_id", None), "sha256": getattr(rec, "sha256", None),
                "bytes": getattr(rec, "bytes", None), "kind": kind, "rel_path": getattr(rec, "rel_path", None)}
        if type(item["id"]) is str and item["id"] not in seen and _valid(
                {"version": 1, "turn": "x", "attachments": [item]}):
            seen.add(item["id"])
            items.append(item)
    return items


def _doc(entry, source):
    if type(entry) is not str or not entry:
        return EMPTY
    # PROPOSEDEDUPE1 (K121 option A): every turn with an entry names it, images or not; the propose dedupe keys on it
    doc = {"version": 1, "turn": entry, "attachments": [] if source is None else _attachments(entry, source)}
    return doc if _valid(doc) else EMPTY


def _write(manifest, doc):
    data = json.dumps(doc).encode("utf-8")
    target = Path(manifest)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=".current-", suffix=".tmp")
    tmp = Path(name)
    try:
        with io.FileIO(fd, "wb") as f:  # mkstemp's own descriptor: no path re-opened, no custom opener
            if f.write(data) != len(data):
                raise OSError("short manifest write")
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)  # cleanup of our own temp file only
        raise


def prepare(service_root, entry, source):
    """Write this turn's manifest; True when the server may get --turn/--att-root. Never raises."""
    try:
        checked = _checked(service_root, ("refused_name",))
        if type(checked) is brain_session.Refused:
            raise ValueError(checked.code)
        manifest, att_root = checked
        _write(manifest, _doc(entry, source))
        return Path(att_root).is_dir()
    except Exception as exc:  # noqa: BLE001
        _log.warning("brain turn manifest not written (%s); the turn runs without images", type(exc).__name__)
        return False


def clear(service_root, quiet=False):
    """Reset the manifest to no turn and no attachments; True when written. Never raises."""
    try:
        checked = _checked(service_root, ("refused_name",))
        if type(checked) is brain_session.Refused:
            raise ValueError(checked.code)
        _write(checked[0], EMPTY)
        return True
    except Exception as exc:  # noqa: BLE001
        if not quiet:
            _log.warning("brain turn manifest not reset (%s)", type(exc).__name__)
        return False
