"""DICTATE3A: the dictation key (Delete) as three presses: start, stop, send. Pure: no Qt, no I/O.

idle -press-> recording -press-> transcribing -draft inserted-> review -press-> send.
review -> edit on a user edit or a user caret move; in edit the key does nothing here.
Esc in recording or review gives back the composer's pre-dictation text.
Nothing is sent from here: press() only names what the window does. No public method raises.
"""

from dataclasses import dataclass

# A press this soon after the draft landed is a bounce, never a send: 3 x the window's 100 ms dictation
# tick and above the ~250 ms keyboard auto-repeat delay, so a held or double-struck Delete cannot send.
DEBOUNCE = 0.3
EMPTY_NOTE = "Gönderilecek metin yok"


@dataclass(frozen=True)
class Refused:
    reason: str


class Dictate3:
    def __init__(self, clock):
        self._clock = clock
        self.state = "idle"
        self.ignored = 0
        self.note = ""
        self._before = None
        self._caret = None
        self._at = None

    def press(self, flow_word, text):
        """One key press -> "toggle", "send", "empty", "key" or "ignore"; a Refused on bad input."""
        try:
            self.note = ""
            if flow_word is not None and type(flow_word) is not str or type(text) is not str:
                self.ignored += 1
                return Refused("bad_input")
            if self.state == "edit":
                return "key"  # the user is editing: Delete is their key, never the shortcut
            if flow_word == "transcribing":
                self.ignored += 1
                return "ignore"
            if self.state == "review":
                now = self._now()
                # rounded to 1 ms: 100.3 - 100.0 is 0.2999... in floats and must not count as inside the window
                if now is None or self._at is None or 0 <= round(now - self._at, 3) < DEBOUNCE:
                    self.ignored += 1
                    return "ignore"
                if not text.strip():
                    self.note = EMPTY_NOTE
                    return "empty"
                self._idle()
                return "send"
            if self.state == "idle" or flow_word is None:
                self._idle()
                self.state, self._before = "recording", text
            return "toggle"
        except Exception:
            return Refused("internal")

    def sync(self, flow_word):
        """Follow the flow after a press or a tick; a flow that ended without a draft leaves idle."""
        try:
            if flow_word == "transcribing" and self.state == "recording":
                self.state = "transcribing"
            elif flow_word is None and self.state in ("recording", "transcribing"):
                self._idle()  # a failure (the "dict" notice shows it) or a cancel
            elif flow_word is not None and self.state in ("review", "edit"):
                self._idle()  # another control started a dictation: this review is over
        except Exception:
            pass

    def inserted(self, caret):
        """The draft landed with the caret at caret (UTF-16 units); a key session enters review."""
        try:
            if self.state in ("recording", "transcribing"):
                self.state, self._caret, self._at = "review", caret, self._now()
        except Exception:
            pass

    def edited(self, text):
        """A user edit: review becomes edit (idle once emptied); while recording it is the new pre-dictation text."""
        try:
            self.note = ""
            if self.state in ("review", "edit"):
                self.state = "edit" if text != "" else "idle"
            elif self.state == "recording" and type(text) is str:
                self._before = text
        except Exception:
            pass

    def caret(self, cursor, sel_end):
        """A caret move; the insert's own caret placement is not the user's."""
        try:
            if self.state == "review" and not (cursor == sel_end == self._caret):
                self.state = "edit"
        except Exception:
            pass

    def cancel(self):
        """Esc: the text to put back in recording or review, else None; always idle afterwards."""
        try:
            back = self._before if self.state in ("recording", "review") else None
            self._idle()
            return back
        except Exception:
            return None

    def _now(self):
        try:
            now = self._clock()
        except Exception:
            return None
        return float(now) if type(now) in (int, float) and -1e15 < now < 1e15 else None

    def _idle(self):
        self.state, self.note, self._before, self._caret, self._at = "idle", "", None, None, None
