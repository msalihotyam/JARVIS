"""FACECOMP1: the composer as a pure state machine.

One machine drives both the window's bottom bar ("full") and the ring's small
box ("mini"). Two permanent rules from Salih are built in:
  - talk is a click toggle: only a second talk_toggle (button or hotkey, the
    same) or talk_cancel ends listening; there is no timer, silence or level
    event;
  - send_text is emitted by the send event and by nothing else.
step() never raises: a bad, late or unknown event returns a Refusal and the
state unchanged. No clock, thread, Qt or I/O lives here.
"""

from __future__ import annotations

import math
import unicodedata
from dataclasses import dataclass, replace

# Mirrors MAX_SEND_CHARS of the face port (FACEPORT1); imported from there once it lands.
MAX_SEND_CHARS = 4000
SEPARATOR = " "

EMPTY, TYPING, LISTENING, TRANSCRIBING, UNDERSTOOD = "empty", "typing", "listening", "transcribing", "understood"
STATES = (EMPTY, TYPING, LISTENING, TRANSCRIBING, UNDERSTOOD)
SOURCES = ("button", "hotkey")
MODES = ("sesli", "yazili")
LINKS = ("ok", "unreachable")
VARIANTS = ("full", "mini")
BUSY = (LISTENING, TRANSCRIBING)

# Effect names match the face port commands (talk_cancel is added there by FACEPORTGAP1).
SEND_TEXT, TALK_START, TALK_STOP, TALK_CANCEL, SET_MODE = "send_text", "talk_start", "talk_stop", "talk_cancel", "set_mode"


@dataclass(frozen=True)
class Event:
    name: str
    args: tuple = ()


def event(name, *args) -> Event:
    return Event(name, args)


@dataclass(frozen=True)
class Effect:
    name: str
    value: object = None


@dataclass(frozen=True)
class Refusal:
    reason: str


@dataclass(frozen=True)
class Segment:
    """The last transcript as appended: text == prefix + final while unedited."""
    prefix: str
    final: str
    raw: str | None  # None: corrections ambiguous, undo refused


@dataclass(frozen=True)
class Composer:
    state: str = EMPTY
    text: str = ""
    attachments: frozenset = frozenset()
    link: str = "ok"
    mode: str = "yazili"
    variant: str = "full"
    corrections: tuple = ()
    segment: Segment | None = None
    before: Composer | None = None  # the composer as it was when listening began (talk_cancel restores it)


@dataclass(frozen=True)
class View:
    can_send: bool
    send_reason: str
    talk_label: str  # "Konuş" | "Bitir"
    elapsed_seconds: int | None


def _text_state(text: str) -> str:
    return TYPING if text else EMPTY


def _is_text(value) -> bool:
    return type(value) is str  # a str subclass could override str methods: refused


def _blank(text: str) -> bool:
    # zero-width / format / control characters alone are not something to send
    return all(c.isspace() or unicodedata.category(c) in ("Cf", "Cc") for c in text)


def send_reason(c: Composer) -> str:
    """"" when send is allowed, else why not."""
    if c.link != "ok":
        return "link_unreachable"
    if c.state in BUSY:
        return c.state
    if _blank(c.text) and not c.attachments:
        return "nothing_to_send"
    if len(c.text) > MAX_SEND_CHARS:
        return "too_long"
    try:
        c.text.encode("utf-8")
    except UnicodeEncodeError:
        return "invalid_text"
    return ""


def view(c: Composer, elapsed=None) -> View:
    """elapsed: seconds since talk_start, measured by the caller (no clock here)."""
    reason = send_reason(c)
    seconds = None
    if c.state == LISTENING and type(elapsed) is int and elapsed >= 0:
        seconds = elapsed  # a huge int stays exact; math.isfinite would overflow on it
    elif c.state == LISTENING and type(elapsed) is float and math.isfinite(elapsed) and elapsed >= 0:
        seconds = int(elapsed)
    return View(reason == "", reason, "Bitir" if c.state == LISTENING else "Konuş", seconds)


def step(c, ev):
    """(composer, event) -> (composer, tuple of Effect) or (composer, Refusal)."""
    try:  # isinstance and the Event attributes too: a hostile __class__ or a field-less Event must not escape
        if not isinstance(c, Composer) or not isinstance(ev, Event):
            return c, Refusal("bad_input")
        handler = _HANDLERS.get(ev.name) if _is_text(ev.name) else None
        if handler is None or type(ev.args) is not tuple:
            return c, Refusal("unknown_event")
        return handler(c, *ev.args)
    except TypeError:
        return c, Refusal("bad_arguments")
    except Exception:  # never raise into the UI; a malformed composer record ends here
        return c, Refusal("internal")


def _refuse(c, reason):
    return c, Refusal(reason)


def _restore(c):
    # text and attachments are frozen while busy; link and mode are live and stay current
    return replace(c.before, link=c.link, mode=c.mode)


def _text_edited(c, text):
    if not _is_text(text):
        return _refuse(c, "text_not_str")
    if c.state in BUSY:
        return _refuse(c, c.state)  # cancel must give back exactly the pre-listening text
    if text == c.text:
        return c, ()
    return replace(c, state=_text_state(text), text=text), ()


def _talk_toggle(c, source):
    if not _is_text(source) or source not in SOURCES:
        return _refuse(c, "bad_source")
    if c.state == LISTENING:
        return replace(c, state=TRANSCRIBING), (Effect(TALK_STOP),)
    if c.state == TRANSCRIBING:
        return _refuse(c, "transcribing")
    return replace(c, state=LISTENING, before=c), (Effect(TALK_START),)


def _talk_cancel(c):
    if c.state not in BUSY or c.before is None:
        return _refuse(c, "not_listening")
    return _restore(c), (Effect(TALK_CANCEL),)


def _raw_form(final, corrections):
    """Undo (raw, fixed) pairs left to right; None if a fixed form is not in the text."""
    out, pos = [], 0
    for raw, fixed in corrections:
        at = final.find(fixed, pos)
        if at < 0:
            return None
        out += [final[pos:at], raw]
        pos = at + len(fixed)
    return "".join(out) + final[pos:]


def _ambiguous(final, corrections):
    """True when a fixed form occurs (overlaps and inside other words counted) more often than corrections list it.

    The glossary leaves already-canonical spans alone, so an extra occurrence makes the undo position a guess.
    """
    fixed = [f for _, f in corrections]
    return any(sum(final.startswith(f, i) for i in range(len(final))) != fixed.count(f) for f in set(fixed))


def _transcript(c, text, corrections):
    if c.state != TRANSCRIBING or c.before is None:
        return _refuse(c, "not_transcribing")  # late or duplicate
    if not _is_text(text) or type(corrections) not in (list, tuple):
        return _refuse(c, "bad_transcript")
    pairs = tuple(tuple(p) if type(p) in (list, tuple) else p for p in corrections)
    if not all(type(p) is tuple and len(p) == 2 and all(_is_text(s) for s in p) and p[1] for p in pairs):
        return _refuse(c, "bad_corrections")
    final = text.strip()
    raw = _raw_form(final, pairs)
    if raw is None:
        return _refuse(c, "bad_corrections")
    if not final:  # nothing heard: back to where listening began
        return _restore(c), ()
    # separator rule: one space between old text and transcript unless the old text is empty or ends in whitespace
    prefix = c.text + SEPARATOR if c.text and not c.text[-1].isspace() else c.text
    if _ambiguous(final, pairs):
        raw = None  # keep the transcript, refuse undo
    return replace(c, state=UNDERSTOOD, text=prefix + final, corrections=pairs,
                   segment=Segment(prefix, final, raw), before=None), ()


def _transcript_failed(c, reason):
    if c.state != TRANSCRIBING or c.before is None:
        return _refuse(c, "not_transcribing")
    if not _is_text(reason):
        return _refuse(c, "bad_reason")
    return _restore(c), ()


def _undo_corrections(c):
    s = c.segment
    if c.state in BUSY or s is None or not c.corrections or c.text != s.prefix + s.final:
        return _refuse(c, "nothing_to_undo")
    if s.raw is None:
        return _refuse(c, "ambiguous_corrections")
    return replace(c, text=s.prefix + s.raw, corrections=(), segment=None), ()


def _attach_added(c, chip):
    if c.variant != "full":
        return _refuse(c, "mini_has_no_attachments")
    if not _is_text(chip) or _blank(chip):
        return _refuse(c, "bad_chip")
    if c.state in BUSY:
        return _refuse(c, c.state)
    if chip in c.attachments:
        return _refuse(c, "already_attached")
    return replace(c, attachments=c.attachments | {chip}), ()


def _attach_removed(c, name):
    if c.variant != "full":
        return _refuse(c, "mini_has_no_attachments")
    if c.state in BUSY:
        return _refuse(c, c.state)
    if not _is_text(name) or name not in c.attachments:
        return _refuse(c, "not_attached")
    return replace(c, attachments=c.attachments - {name}), ()


def _send(c):
    reason = send_reason(c)
    if reason:
        return _refuse(c, reason)
    out = Effect(SEND_TEXT, (c.text, tuple(sorted(c.attachments))))
    return Composer(link=c.link, mode=c.mode, variant=c.variant), (out,)


def _mode_set(c, mode):
    if not _is_text(mode) or mode not in MODES:
        return _refuse(c, "bad_mode")
    return replace(c, mode=mode), (Effect(SET_MODE, mode),)


def _link_changed(c, link):
    if not _is_text(link) or link not in LINKS:
        return _refuse(c, "bad_link")
    return replace(c, link=link), ()


_HANDLERS = {
    "text_edited": _text_edited, "talk_toggle": _talk_toggle, "talk_cancel": _talk_cancel,
    "transcript": _transcript, "transcript_failed": _transcript_failed, "undo_corrections": _undo_corrections,
    "attach_added": _attach_added, "attach_removed": _attach_removed, "send": _send,
    "mode_set": _mode_set, "link_changed": _link_changed,
}
