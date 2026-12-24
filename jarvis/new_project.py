# pyright: strict
"""Make the fresh git repository of a new project.

``create`` checks the name, then asks ``write_stage`` for the repository. The
caller passes the parent folder: it has no default, so nothing here can reach
the real profile by itself. A doubtful name is refused, never repaired.
Not wired yet; the later caller is slice AC7WIRE1.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from jarvis.trusted_exec import TrustedExecutableError
from jarvis.write_stage import StageError, StageManager

# One path component: letters and digits of any script plus plain punctuation, so no separator, drive,
# stream, wildcard, "~1", control or bidi character; no dot in front, no dot or space at the end.
_NAME = re.compile(r"\w[\w .,()&+#'-]{0,79}(?<![ .])")
# Win32 opens a device for these under any case or extension; superscript digits count too.
_DEVICE = re.compile(r"(?:con|prn|aux|nul|(?:com|lpt)[0-9\u00b9\u00b2\u00b3]) *(?:\..*)?", re.IGNORECASE)


@dataclass(frozen=True)
class Refused:
    """``name``: not a safe folder name. ``place``: the parent is not a full path on
    a local drive. ``not_created``: the folder exists, is behind a link, or could
    not be made (a git failure can leave a partial folder behind)."""

    reason: str


def create(parent: object, name: object) -> Path | Refused:
    """The new repository ``parent/name`` with one empty first commit, or why not."""
    if type(name) is not str or not _NAME.fullmatch(name) or _DEVICE.fullmatch(name):
        return Refused("name")
    # A relative parent would land in the working folder, a share would be network access.
    if not isinstance(parent, Path) or not parent.is_absolute() or parent.drive[1:] != ":":
        return Refused("place")
    try:
        # The parent as workspace also refuses a git planted inside it.
        return StageManager(parent).create_repo(parent / name)
    except (StageError, TrustedExecutableError, OSError, RuntimeError, ValueError):
        return Refused("not_created")
