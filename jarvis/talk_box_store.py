"""Talk box store (BRAINTOOLSRV1B): the brain tool server's ``propose`` writer.

``store_for(layout)`` returns ``store(data) -> name``: the record bytes land as
``<inbox>/<name>.json``, written first to ``<name>.part`` (opened "xb") and
published with ``os.link``, so an existing file or link at the target name is
never overwritten or followed. Only bytes up to the brain tool server's record
cap are accepted. A refusal is a ``Refused`` value; the one raise is after
three name collisions in a row (the tool server turns it into store_failed).
"""

from __future__ import annotations

import os
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from jarvis import brain_tools, talk_home

TRIES = 3
_NAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


@dataclass(frozen=True)
class Refused:
    reason: str


def new_name() -> str:
    return "rec-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]


def open_box(root):
    """talk_home.ensure(root) then store_for: a store callable or a Refused, never a raise."""
    try:
        home = talk_home.ensure(root)
    except Exception:  # ensure is guarded; fail closed anyway
        return Refused("HOME_FAILED")
    if type(home) is not talk_home.Layout:
        return Refused(str(getattr(home, "code", "HOME_REFUSED")))
    return store_for(home)


def store_for(home, *, name=new_name):
    """A store writing only inside home.inbox, or Refused if home is not a real talk_home Layout."""
    try:
        ok = type(home) is talk_home.Layout and talk_home.layout(home.root) == home
    except Exception:
        ok = False
    if not ok:
        return Refused("not_a_layout")
    inbox = home.inbox

    def store(data):
        if type(data) is not bytes or len(data) > brain_tools.MAX_RECORD_BYTES:
            return Refused("bad_record")
        for _ in range(TRIES):
            stem = name()
            if type(stem) is not str or not _NAME.fullmatch(stem) or stem.startswith("."):
                return Refused("bad_name")
            outcome = _publish(inbox, stem, data)
            if outcome is not None:
                return outcome
        raise FileExistsError("no free record name after %d tries" % TRIES)

    return store


def _publish(inbox, stem, data):
    """stem on success, a Refused on an I/O error, None when the name is taken."""
    part = os.path.join(inbox, stem + ".part")
    try:
        fh = open(part, "xb")  # O_EXCL: never opens an existing file or link
    except FileExistsError:
        return None
    except OSError:
        return Refused("write_failed")  # not created by us: nothing to remove
    try:
        with fh:
            fh.write(data)
        os.link(part, os.path.join(inbox, stem + ".json"))  # fails if anything (file or link) is there
    except FileExistsError:
        _drop(part)
        return None
    except OSError:
        _drop(part)
        return Refused("write_failed")
    _drop(part)  # the record is published either way; a stray .part is only litter
    return stem


def _drop(part):
    try:
        os.unlink(part)
    except OSError:
        pass
