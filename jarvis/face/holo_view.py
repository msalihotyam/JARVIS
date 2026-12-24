"""E2CORE1: decide what the instant view shows. Pure decision, nothing wired yet.

``open_view(current, kind, name, root)`` -> ``View(kind, path)`` or ``Refused(reason)``; never raises.
``current`` is the view already on screen (None when closed), ``name`` a bare file name in the
outputs folder ``root``. File content is not read here.
"""

import os
from dataclasses import dataclass

# What a plain card can draw: view kind -> the one file suffix, lower case as written.
KINDS = {"text": ".md", "table": ".csv", "image": ".svg"}


@dataclass(frozen=True)
class View:
    kind: str
    path: str


@dataclass(frozen=True)
class Refused:
    """No view; reason is a fixed code, never input text."""
    reason: str


def open_view(current, kind, name, root):
    if current is not None:
        return Refused("already_open")
    if type(kind) is not str or kind not in KINDS:
        return Refused("unknown_kind")
    # Before any file system call: resolving a UNC root would touch the network.
    if type(root) is not str or not os.path.isabs(root) or root.replace("/", "\\").startswith("\\\\"):
        return Refused("bad_root")
    # Python 3.12 and older call "\\out" absolute, though it means whichever drive is current.
    if os.name == "nt" and not os.path.splitdrive(root)[0]:
        return Refused("bad_root")
    if type(name) is not str or any(c in name for c in "/\\:"):
        return Refused("bad_name")
    try:
        base = os.path.realpath(root, strict=True)
        path = os.path.realpath(os.path.join(base, name), strict=True)
    except FileNotFoundError:
        return Refused("not_found")
    except (OSError, ValueError):
        return Refused("unreadable")
    if os.path.normcase(os.path.dirname(path)) != os.path.normcase(base):
        return Refused("outside_outputs")
    # The resolved file too: a link or a short alias inside root can lead to another file type.
    if not (name.endswith(KINDS[kind]) and path.endswith(KINDS[kind])):
        return Refused("kind_mismatch")
    if not os.path.isfile(path):
        return Refused("not_a_file")
    return View(kind, path)
