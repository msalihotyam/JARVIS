"""What an output file may be called and how large its text may be, for the window's side (FACEPACK3).

Pure: no file system access, no path and no other module of ours, so the package of the
second device can carry it without the brain's writer. brain_out holds the same rule for the
service; test_face_pack.test_the_name_rule_is_the_one_of_brain_out fails when the two differ.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

KINDS = (".csv", ".md", ".html", ".svg", ".docx", ".xlsx", ".pptx", ".pdf")
MAX_NAME = 100
MAX_TEXT_BYTES = 2 * 1024 * 1024
MAX_SUFFIX = 99

_NAME = re.compile("[A-Za-z0-9 ._\\-çğıöşüÇĞİÖŞÜ]{1,%d}" % MAX_NAME)
_RESERVED = frozenset(["CON", "PRN", "AUX", "NUL"]
                      + ["COM%d" % i for i in range(1, 10)] + ["LPT%d" % i for i in range(1, 10)])


@dataclass(frozen=True)
class Refusal:
    code: str


def name_refusal(name, kind):
    """None when name is a plain allowed file name of that kind, else Refusal. No file system access."""
    if type(kind) is not str or kind not in KINDS:
        return Refusal("bad_kind")
    if type(name) is not str or not _NAME.fullmatch(name):
        return Refusal("bad_name")  # separators, ":", controls and look-alikes are outside the class
    if name[0] in ". " or name[-1] in ". " or ".." in name:
        return Refusal("bad_name")
    if not name.endswith(kind) or len(name) == len(kind):
        return Refusal("kind_mismatch")  # exact, lower case: "x.MD" is not ".md"
    if name.split(".")[0].rstrip(" ").upper() in _RESERVED:
        return Refusal("bad_name")  # CON.md, nul .csv, LPT1.x.md
    return None
