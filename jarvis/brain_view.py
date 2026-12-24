"""BRAINVIEW1B: the brain's one image viewer, opening only attachments named in the turn manifest.

Built with an absolute manifest path and an absolute attachment root; without
both, every call answers Refused("no_attachment"). The manifest is re-read at
every call: {"version": 1, "turn": str, "attachments": [{"id", "sha256",
"bytes", "kind", "rel_path"}]}. A view checks, in order: the id is in the
manifest, the file stays inside the root (no link, junction or reparse point
on the way), the read is capped at MAX_BYTES, the sha256 matches, and the
IMGHEAD1 header is a still png/jpeg/webp of the manifest kind, each side at
most MAX_SIDE. Nothing here writes, and nothing raises.

XLSXSRC1: the manifest may also name this turn's .xlsx files. view() refuses
them as "unsupported"; read_xlsx() gives the bytes of one after the same id,
path, cap and sha256 checks, plus the manifest's byte count. The bytes are not
opened as a workbook here, and no text of them leaves this module.
"""

import base64
import hashlib
import json
import os
import re
import stat
from dataclasses import dataclass

from jarvis import image_header

MAX_BYTES = 5 * 1024 * 1024
MAX_SIDE = 8000
MAX_MANIFEST_BYTES = 64 * 1024
MAX_ATTACHMENTS = 64
KINDS = ("png", "jpeg", "webp")  # what view() shows
FILE_KINDS = ("xlsx",)  # what read_xlsx() reads, never an image
ENTRY_KEYS = {"id", "sha256", "bytes", "kind", "rel_path"}

_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_TURN = re.compile(r"[\x21-\x7e]{1,128}")
_SHA = re.compile(r"[0-9a-f]{64}")
# one path part: no "..", ":" stream, "~1" short name, space, trailing dot or separator
_PART = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,127}")
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)


@dataclass(frozen=True)
class Refused:
    reason: str


def _no_dupes(pairs):
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        raise ValueError("duplicate key")
    return dict(pairs)


def _no_constant(_name):
    raise ValueError("constant")


def _parts(rel_path):
    """rel_path's parts if every one is a plain name, else None."""
    if type(rel_path) is not str:
        return None
    parts = rel_path.split("/")
    if len(parts) > 8 or not all(_PART.fullmatch(p) and not p.endswith(".") for p in parts):
        return None
    return parts


def _entry(item):
    if type(item) is not dict or set(item) != ENTRY_KEYS:
        return None
    size = item["bytes"]
    if (type(item["id"]) is not str or not _ID.fullmatch(item["id"])
            or type(item["sha256"]) is not str or not _SHA.fullmatch(item["sha256"])
            or type(size) is not int or not 0 < size <= MAX_BYTES
            or item["kind"] not in KINDS + FILE_KINDS or _parts(item["rel_path"]) is None):
        return None
    return item


def parse_manifest(data):
    """Manifest bytes -> (turn, {id: entry}) or None."""
    try:
        if type(data) is not bytes or len(data) > MAX_MANIFEST_BYTES:
            return None
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=_no_dupes, parse_constant=_no_constant)
        if (type(doc) is not dict or set(doc) != {"version", "turn", "attachments"}
                or type(doc["version"]) is not int or doc["version"] != 1
                or type(doc["turn"]) is not str or not _TURN.fullmatch(doc["turn"])
                or type(doc["attachments"]) is not list or len(doc["attachments"]) > MAX_ATTACHMENTS):
            return None
        entries = [_entry(item) for item in doc["attachments"]]
        if any(e is None for e in entries):
            return None
        by_id = {e["id"]: e for e in entries}
        if len(by_id) != len(entries):  # duplicate ids
            return None
        return doc["turn"], by_id
    except Exception:  # bad UTF-8, bad JSON, RecursionError
        return None


def _linked(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & _REPARSE)


class Viewer:
    """The injected viewer: turn(), view(id, turn) and read_xlsx(id, turn); every answer a value or a Refused."""

    def __init__(self, manifest_path=None, att_root=None):
        ok = all(type(p) is str and "\x00" not in p and os.path.isabs(p) for p in (manifest_path, att_root))
        self._manifest = manifest_path if ok else None
        self._root = att_root if ok else None

    def _read_manifest(self):
        if self._manifest is None:
            return None
        try:
            with open(self._manifest, "rb") as f:
                data = f.read(MAX_MANIFEST_BYTES + 1)
        except Exception:
            return None
        return parse_manifest(data)

    def turn(self):
        """The current manifest's turn id, or Refused("no_attachment")."""
        manifest = self._read_manifest()
        return Refused("no_attachment") if manifest is None else manifest[0]

    def view(self, attachment_id, turn):
        """-> (mime, base64 text) or Refused; turn is the one turn() answered."""
        try:
            return self._view(attachment_id, turn)
        except Exception:  # RecursionError, MemoryError subclasses of Exception included
            return Refused("unreadable")

    def read_xlsx(self, attachment_id, turn):
        """-> the bytes of this turn's attached .xlsx or Refused; turn is the one turn() answered."""
        try:
            found = self._checked(attachment_id, turn, FILE_KINDS)
            if isinstance(found, Refused):
                return found
            entry, data = found
            return data if len(data) == entry["bytes"] else Refused("size_mismatch")
        except Exception:  # as in view
            return Refused("unreadable")

    def _checked(self, attachment_id, turn, kinds):
        """(entry, its bytes) of an attachment of this turn and of one of the kinds, or Refused."""
        manifest = self._read_manifest()
        if manifest is None:
            return Refused("no_attachment")
        if manifest[0] != turn:
            return Refused("turn_changed")
        entry = manifest[1].get(attachment_id) if type(attachment_id) is str else None
        if entry is None:
            if kinds is KINDS and not any(e["kind"] in KINDS for e in manifest[1].values()):
                return Refused("no_attachment")  # only workbooks: the turn has no image at all
            return Refused("unknown_id")
        if entry["kind"] not in kinds:  # before the file is opened
            return Refused("unsupported")
        data = self._read(_parts(entry["rel_path"]))
        if isinstance(data, Refused):
            return data
        if hashlib.sha256(data).hexdigest() != entry["sha256"]:
            return Refused("sha_mismatch")
        return entry, data

    def _view(self, attachment_id, turn):
        found = self._checked(attachment_id, turn, KINDS)
        if isinstance(found, Refused):
            return found
        entry, data = found
        header = image_header.read_header(data)
        if isinstance(header, image_header.Refused):
            return Refused(header.reason)
        if header.kind != entry["kind"]:
            return Refused("kind_mismatch")
        if header.width > MAX_SIDE or header.height > MAX_SIDE:
            return Refused("too_big")
        mime = image_header.mime(header.kind)
        if type(mime) is not str:
            return Refused("unsupported")
        return mime, base64.b64encode(data).decode("ascii")

    def _read(self, parts):
        root = os.path.realpath(self._root)
        path = root
        for part in parts:  # no link or reparse point below the root
            path = os.path.join(path, part)
            if _linked(os.lstat(path)):
                return Refused("unsafe_path")
        if os.path.commonpath([root, os.path.realpath(path)]) != root:
            return Refused("unsafe_path")
        before = os.lstat(path)
        if not stat.S_ISREG(before.st_mode):
            return Refused("unsafe_path")
        with open(path, "rb") as f:
            if not os.path.samestat(before, os.fstat(f.fileno())):  # swapped after the checks
                return Refused("unsafe_path")
            data = f.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return Refused("too_large")
        return data
