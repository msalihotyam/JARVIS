"""Validate and store a conversation attachment without opening its contents as a document."""

import io
import ntpath
import os
import re
import stat
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from jarvis import office_zip

DEFAULT_MAX_BYTES = 20 * 1024 * 1024
_TEXT_KINDS = {"txt", "md", "csv", "json"}
_OFFICE_PARTS = {"xlsx": "xl/workbook.xml", "docx": "word/document.xml",
                 "pptx": "ppt/presentation.xml"}
_MANIFEST = "[Content_Types].xml"
_MAIN_TYPES = {**office_zip._MAIN, "xlsx": office_zip._OOXML + "spreadsheetml.sheet.main+xml"}
_MACRO_NAMES = tuple(mark for mark in office_zip._MARKS["macro"] if mark != "macroenabled")  # that one is in types only
_MAGIC = {b"\x89PNG\r\n\x1a\n": "png", b"\xff\xd8\xff": "jpg", b"%PDF-": "pdf"}
_ALLOWED_KINDS = _TEXT_KINDS | _OFFICE_PARTS.keys() | set(_MAGIC.values()) | {"webp"}
_TRIM = re.compile(r"^[\s.]+|[\s.]+$")
_RESERVED = re.compile(r"(?i)CON|PRN|AUX|NUL|(?:COM|LPT)[0-9¹²³]")
# Default_Ignorable_Code_Point (DerivedCoreProperties); Cc/Cf alone misses CGJ, variation selectors and fillers.
_IGNORABLE = re.compile(
    "[­͏؜ᅟᅠ឴឵᠋-᠏​-‏‪-‮⁠-⁯"
    "ㅤ︀-️﻿ﾠ￰-￸\U0001bca0-\U0001bca3\U0001d173-\U0001d17a\U000e0000-\U000e0fff]"
)


class AttachmentRefused(ValueError):
    """A refusal with a stable, machine-readable reason code."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class AttachmentRecord:
    sha256: str
    bytes: int
    kind: str
    display_name: str
    relative_path: str


def _office_kind(content: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            kinds = _declared_kinds(archive)
    except Exception as exc:  # zipfile and expat raise many types on crafted input
        raise AttachmentRefused("invalid_content") from exc
    if len(kinds) != 1:
        raise AttachmentRefused("invalid_content")
    return kinds[0]


def _type_or_none(name: str, types: dict[str, str]) -> str:
    try:
        return office_zip._type_of(name, types)
    except office_zip._No:  # a stray part without a type does not decide for the file
        return ""


_MAX_PART_NAME = 1024  # a longer name is no part of an Office file
# ".bin" or ".xml" is the real end of the name unless the rest behind it is ordinary text with a further ending
# ("a.xml.png"). Only the first one is judged, as its rest holds the others: one pass, however long the name is.
_MACRO_END = re.compile(r"\.(?:bin|xml)")
_FURTHER_END = re.compile(r"[\w. ()+,&'=@!~\[\]{}-]*\.(?!bin|xml)\w+")


def _ends_as_macro(name: str) -> bool:
    first = _MACRO_END.search(name)
    return first is not None and not _FURTHER_END.fullmatch(name, first.end())


def _macro_name(name: str, types: dict[str, str]) -> bool:
    """A known macro part name, unless it is a declared picture in a media folder."""
    if not any(mark in name for mark in _MACRO_NAMES):
        return False
    return ("/media/" not in name or _ends_as_macro(name)
            or not _type_or_none(name, types).startswith("image/"))


def _declared_kinds(archive: zipfile.ZipFile) -> list[str]:
    """The kinds whose main part is present and declared as such; ValueError on macros or a doubtful package.

    Only the manifest is opened. Links, charts and embedded objects are not judged here.
    """
    members = archive.infolist()
    names = [info.orig_filename for info in members]
    folded = Counter(name.casefold() for name in names)  # Office reads part names without case
    if len(members) > office_zip.MAX_MEMBERS or folded[_MANIFEST.casefold()] != 1:
        raise ValueError("members")
    info = members[names.index(_MANIFEST)]
    # zipfile bounds a read only for these two methods; the others inflate whole blocks.
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) or info.file_size > office_zip.MAX_MANIFEST:
        raise ValueError("manifest")
    with archive.open(info) as part:
        data = part.read(office_zip.MAX_MANIFEST + 1)

    types: dict[str, str] = {}
    written = list(names)  # case folding can make a name longer
    for tag, row in office_zip._rows(data, "Types", [office_zip.MAX_ELEMENTS, office_zip.MAX_RELATIONSHIPS],
                                     prefixed=True):
        written.append("." + row["Extension"] if tag == "Default" else row["PartName"])
        key = written[-1].casefold()
        if key in types or not row["ContentType"].strip():
            raise ValueError("types")
        types[key] = row["ContentType"].casefold()
    if any(mark in kind for kind in types.values() for mark in office_zip._MARKS["macro"]):
        raise ValueError("macro")
    if any(len(name.removeprefix("/")) > _MAX_PART_NAME for name in written):
        raise ValueError("name")
    if any(_macro_name(name.removeprefix("/"), types) for name in (*folded, *types)):
        raise ValueError("macro")
    return [kind for kind, part in _OFFICE_PARTS.items()
            if part in names and folded[part] == 1 and _type_or_none(part, types) == _MAIN_TYPES[kind]]


def _display_stem(stem: str, limit: int) -> str:
    """A label that never reads as an NTFS stream, 8.3 alias, device name or trimmed Windows name."""
    stem = "".join(char for char in stem if unicodedata.category(char) not in {"Cc", "Cf", "Cs"})
    stem = re.sub(r"~(?=\d)", "_", _IGNORABLE.sub("", stem).split(":", 1)[0])
    stem = _TRIM.sub("", _TRIM.sub("", stem)[:limit]) or "attachment"
    if _RESERVED.fullmatch(stem.split(".", 1)[0].rstrip()):
        stem = _TRIM.sub("", "_" + stem[:limit - 1])
    return stem


def _check_content(content: bytes, extension: str) -> None:
    kind = next((kind for magic, kind in _MAGIC.items() if content.startswith(magic)), None)
    if content.startswith(b"RIFF") and content[8:12] == b"WEBP":
        kind = "webp"
    elif content.startswith((b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")):
        kind = _office_kind(content)

    if kind is not None or extension not in _TEXT_KINDS:
        if extension != kind:
            raise AttachmentRefused("kind_mismatch")
        return

    if b"\0" in content:
        raise AttachmentRefused("invalid_content")
    try:
        content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise AttachmentRefused("invalid_content") from exc


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def _store(root: Path, destination: Path, content: bytes) -> None:
    try:
        existing = destination.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None:
        if (not stat.S_ISREG(existing.st_mode) or _is_reparse_point(existing)
                or existing.st_size != len(content) or destination.read_bytes() != content):
            raise AttachmentRefused("storage_conflict")
        return

    temp_path = root / f".attach-{uuid4().hex}.tmp"
    temp = temp_path.open("xb")
    try:
        with temp:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)


def intake_attachment(
    root: str | os.PathLike[str],
    filename: str,
    content: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> AttachmentRecord:
    """Accept uploaded bytes into an existing, caller-controlled storage directory."""
    if not content:
        raise AttachmentRefused("empty")
    if len(content) > max_bytes:
        raise AttachmentRefused("too_large")

    name = ntpath.basename(filename)
    stem, suffix = ntpath.splitext(name)
    extension = suffix[1:].lower()
    if extension not in _ALLOWED_KINDS:
        raise AttachmentRefused("unsupported_extension")
    _check_content(content, extension)

    display_name = _display_stem(stem, 120 - len(suffix)) + suffix

    root = Path(root)
    try:
        info = root.lstat()
    except (OSError, ValueError) as exc:
        raise AttachmentRefused("invalid_root") from exc
    if not stat.S_ISDIR(info.st_mode) or _is_reparse_point(info):
        raise AttachmentRefused("invalid_root")

    digest = sha256(content).hexdigest()
    relative_path = f"{digest}.{extension}"
    try:
        _store(root, root / relative_path, content)
    except OSError as exc:
        raise AttachmentRefused("storage_error") from exc
    return AttachmentRecord(digest, len(content), extension, display_name, relative_path)
